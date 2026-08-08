# The command layer — making the deterministic path the real one

Status: **Phases 0–5 built, 2026-08-08 — this plan is executed.** Rationale,
target architecture and execution plan for extracting one deterministic
command surface that the browser UI drives directly and Ignis-the-LLM drives
as a tool. All twenty ops live in `scripts/ignis_ops.py` with a CLI transport
(`op`, `ops`, `plan`), a WebSocket one and a voice one; **the page drives them
directly**, **the router selects one and its arguments**, and Phase 5 deleted
the aliases, the legacy verbs and the drift — so §1.1 below is history rather
than a description of the code, and so is every "will" in the sections after
it. Read this for **why**; read `docs/command-protocol.md` for what the code
does, and it wins wherever the two disagree. Companion to
`docs/web-migration.md` (why the browser) and `docs/web-protocol.md` (the wire
contract, which this changed).

The two things this plan did **not** establish, both still open: nobody has
driven the new page in a browser (there is no browser automation on this
machine, so a green `validate-web.sh` says nothing about how it looks or
behaves under a real click), and router accuracy is **sampled** — a handful of
utterances and the assertions in `plan-intent-map` — not evaluated against the
old intents prompt on a corpus.

---

## 1. What is actually wrong

Not "the LLM is involved" — the LLM is the point. What is wrong is *where the
boundary sits*. Today a model does not merely decide what the user **meant**;
it is in the path that decides what **happens**, and it is in that path even
when the caller already knew the answer exactly.

### 1.1 The board writes English to itself

**Fixed in Phase 3b; this section describes the code as it was.** Clicking a job
row used to do this:

```js
function jobAddress(j) { return 'tell ' + jobTitle(j) + ' to '; }
```

The page holds `j.id === 42`. It throws that away, composes the sentence
`tell Locke to …`, ships it as `{"t":"text"}`, and the server runs
`ignis-ctl.py handle` on it (`scripts/ignis-web.py:918`). That text then goes
through the noise gates, the clarifier (LLM #1, `clarify()`), the router (LLM
#2, `route()`), and lands in `do_send()` — which calls `resolve_job_target()`
(`scripts/ignis-ctl.py:1037`), a **fuzzy** resolver that scores the word
"Locke" against project names and, if nothing matches, returns
`scored[0][1]` — an arbitrary job. Two model calls and a guess to recover an
integer the clicker already had.

### 1.2 There is no execution surface, only prose functions

Every `do_*` interleaves three jobs that want different determinism:

| Concern | Wants | Today |
| --- | --- | --- |
| **resolve** "the clock task" → job 42 | fuzzy, speech-only | inside `do_*` |
| **execute** stop/dispatch/send/undo | exact, auditable | inside `do_*` |
| **phrase** the outcome in Ignis's voice | stochastic, disposable | inside `do_*` |

`do_dispatch` returns `"Very well. Locke takes it — task 4, claude on
tts-amd."` — a sentence. Not a job id, not an ok flag. So the page cannot
render the new task, the CLI cannot be scripted against it, and the validation
suite has to assert on prose. `do_read` (`ignis-ctl.py:1549`) goes further and
*speaks from inside the op*, then returns text the caller also prints.

### 1.3 The five ops that already got this right

The board's row actions (`scripts/ignis-web.py:1284`, `docs/web-protocol.md`
§3.2) are the counter-example, and they were built two months ago by working
out exactly the right rule:

> **A click carries an exact identity.** Row actions use `stop-job-id` and
> `focus-job`, not the spoken `stop-job`. The fuzzy resolvers exist to
> interpret *speech* and deliberately guess when unsure — which is right for a
> voice command and catastrophic for a button labelled "stop task 99".

`load_job_exact()` (`ignis-ctl.py:1779`) exists solely to be the non-guessing
sibling of `resolve_job_target()`. `confirm-id` is keyed on a content-derived
token STT cannot utter. `agent_confirm_take()` binds a confirmation to
(op, kind, id).

That work is already the command layer — for five ops out of roughly twenty,
reached by one bespoke message type, with prose return values, and duplicated
confirmation machinery (`pending.json` for elevation/undo, `hub.agent_confirms`
for row ops). **The proposal is to finish it, not to invent it.**

### 1.4 What the current shape costs

- **Capability is capped by the composer.** The page has no dispatch form, no
  reminder list, no diff view, no project list, no voicemode toggle — because
  every one of those would have to be expressed as an English sentence and
  re-parsed. The UI can only do what someone thought to add a button for *and*
  a phrasing for.
- **Latency on the click path** is ~2–5 s of model time for an operation whose
  arguments were already known (bench: status ~2 s, dispatch ~4 s).
- **Every new capability is a six-file change**: `INTENTS`, `ROUTER_SCHEMA`,
  `ROUTER_PROMPT`, the `handle()` if-chain, a `do_*`, plus docs and the
  validation suite. Nothing generates anything else, so they drift (the
  module docstring at `ignis-ctl.py:9` still advertises `stop-job` and omits
  `stop-job-id`, `focus-job`, `diff`, `undo`, `pending-id`, `reminders`).
- **Tests assert on sentences.** `validate-ignis.sh` is 57 KB largely because
  prose is the only observable.
- **Safety rules are scattered.** `is_private` is checked in `do_send`,
  `do_read`, `gather_status_facts`, `clarify`, `load_projects`, the registry
  writer and the Stop hook — seven places, and 2026-08-07 found two leaks in
  it. One guard on one op boundary is auditable; seven are not.

---

## 2. Target architecture

One module — **`scripts/ignis_ops.py`** — is to mutation what
`scripts/ignis_agents.py` is to reading: the single home, imported by everyone,
copied by no one.

```
 STOCHASTIC (decides what you meant)          DETERMINISTIC (decides nothing)
┌───────────────────────────────────┐        ┌──────────────────────────────┐
│ mic → STT → noise gates → clarify │        │                              │
│      → route(LLM) → bind(fuzzy)   │───────►│   ignis_ops.execute(op,args) │
└───────────────────────────────────┘        │                              │
┌───────────────────────────────────┐        │   exact ids · schema-checked │
│ UI click / CLI / hook             │───────►│   privacy + confirm guards   │
└───────────────────────────────────┘        │   returns FACTS, never prose │
                                             └──────────────┬───────────────┘
                                                            │ result (JSON)
                                    ┌───────────────────────┼──────────────┐
                                    ▼                       ▼              ▼
                              phrase()+speak            render row      print JSON
                              (voice path)              (page)          (CLI/tests)
```

**The boundary rule, in one line:** everything upstream of `execute()` may
guess; nothing downstream of it may. A model's entire output is an op name and
an argument dict, and that invocation is logged before it runs.

### 2.1 An op

```python
@op("job.stop",
    args={"job_id": {"type": "integer"}},
    mutates=True, confirm="token",      # none | token
    speech="Stop a running task.",      # what Ignis is told it can do
    ui=True)                            # exposed to the page
def job_stop(job_id, ctx):
    job = load_job_exact(job_id)
    if job is None:
        return Err("no_such_job", job_id=job_id)
    ...
    return Ok(job_id=job.id, name=job.name, was="running", now="stopped")
```

Five properties, each of which fixes something above:

1. **Exact identities only.** `job_id: int`, `session: {kind, id}`,
   `project_dir: path`. No free-text targets cross the boundary. Unknown id →
   `Err`, never a fallback (generalizing `load_job_exact`'s contract).
2. **Structured result.** `{"ok":bool,"op":str,"data":{…},"error":{"code":…}}`.
   The page renders it, the CLI prints it, tests assert on it, the phrasing
   layer speaks it.
3. **No prose, no speech, no LLM inside an op.** Speaking is the *caller's*
   decision — voice speaks, UI renders, CLI prints. This kills the
   `do_read`-speaks-internally special case.
4. **Guards live here.** Privacy (`is_private`, failing closed), permission
   class, the "never silently default the project" rule. One place, applying
   to voice and click alike.
5. **Introspectable.** The registry renders to JSON Schema. The router prompt's
   op catalog, the page's capability list, `docs/command-protocol.md` and the
   CLI's `--help` are all *generated from it*, so they cannot drift.

### 2.2 The op set (~20)

| Group | Ops |
| --- | --- |
| Read | `status.facts`, `agents.snapshot`, `projects.list`, `job.diff`, `job.read`, `session.read` |
| Jobs | `job.dispatch`, `job.send`, `job.stop`, `job.focus`, `job.undo` |
| Sessions | `session.send`, `session.private`, `session.dismiss` |
| System | `voicemode.set`, `speech.cancel`, `reminder.create`, `reminder.list`, `reminder.cancel` |
| Confirm | `confirm.redeem` (the generic redeem route — today's `confirm-id`) |

**`chat` is deliberately not an op.** It is what happens when the router
selects nothing — conversation, recollection, character. Same for the status
*prose* (`do_status`), the clarifier and the `agentspeak` summarizer: those
stay stochastic on purpose. The goal is not to remove the model. It is that
**the model chooses the verb and the arguments, and never performs the verb.**

### 2.3 Confirmation, unified

There are two confirm mechanisms and one refusal today. They collapse into one
property on the op:

- `confirm="token"` → `execute()` **arms** and returns
  `{"ok":false,"error":{"code":"needs_confirm"},"confirm":{"id":…,"summary":…,"ttl":…}}`.
  The id is derived from `(op, args, captured, expires)` — generalizing
  `pending_token()` (`ignis-ctl.py:1202`) and `agent_confirm_take()`'s op+target
  binding in one rule. **`captured` is in the derivation** because `job.undo`
  must delete exactly the untracked files seen at arm time; see
  `docs/command-protocol.md` §3.2-3.3 for what that buys and what it does not.
- Redeeming is **re-executing the op with its token** —
  `execute(op, args, confirm=id)`. `confirm.redeem(id)` is the generic route
  that looks the record up and delegates to exactly that, for a caller holding
  only an id. Two routes, one code path; a grant that lived only in
  `confirm.redeem` would be skipped by the other, which is precisely the bug
  that shipped in Phase 1b-ii. **The voice path may arm and may never
  redeem** — this rule is load-bearing (see the CONFIRMISH note at
  `ignis-ctl.py:101`) and survives verbatim: `confirm.redeem` is marked
  `voice=False` in the registry, so the router's generated catalog cannot even
  name it, which is a stronger guarantee than today's "route() happens not to
  emit it".
- A mismatch refuses **without consuming** the token (today's rule at
  `ignis-web.py:1371`), so a stale click cannot disarm a live confirmation.

### 2.4 Transports

| Caller | Surface |
| --- | --- |
| CLI / tests / hooks | `ignis-ctl.py op <name> --json '{…}'` → JSON on stdout; `ignis-ctl.py ops` → the catalog |
| Browser | WS `{"t":"op","op":…,"args":{…},"confirm":…}` → `{"t":"op-result",…}` |
| Voice | `handle()` → `route()` → `bind()` → `execute()` → `phrase()` |

One optional extra: `POST /op` with the existing token, for phone shortcuts and
`systemd` timers. Cheap once the layer exists; not required by anything today.

---

## 3. What changes in the voice path

**Built in Phase 4, 2026-08-07; `docs/command-protocol.md` §4.4 is the
contract and wins over this section.** `handle()` keeps its shape and every
gate. Only the middle changed:

```
today:  gates → clarify → route(intent) → do_*(intent)        → speak
after:  gates → clarify → route(op,args) → bind(args) → execute() → phrase() → speak
```

- **`route()`** emits an op and a set of *spoken* descriptions, against a
  schema **generated** from `catalog("voice")`. Adding a `voice=True` op
  exposes it to Ignis for free — that is the "same commands" half of the goal.
  One thing this section did not say and should have: the generated schema is
  also what makes the identity separation *structural*. Its properties are
  `SPOKEN_SLOTS` and never an op's `args`, and the registry refuses at import
  to let a slot share a name with an exact-typed argument — so there is no
  `job_id` in the schema for a model to invent one into.
- **`bind()`** is where all remaining fuzziness is quarantined:
  `resolve_job_target`, `resolve_session_target`, `resolve_project`,
  focus/codename resolution, `parse_when`, the job-vs-session preference, the
  named-private refusal, `IGNIS_DISPATCH_DEFAULT`. It turns `"the clock task"`
  into `{"job_id": 42}` — or asks a clarifying question, or refuses with a
  *code*. It is the only thing that guesses, it is pure, and
  `ignis-ctl.py plan "stop task 42"` prints exactly
  `{"op":"job.stop","args":{"job_id":42}}` without executing it. The purity
  had one consequence worth recording: the clarify-pending write that the
  dispatch question needs is the *caller's*, not bind's, or `plan` would arm
  a pending question every time it reported one.
- **`phrase()`** takes the op result. Where truth matters it stays templated
  (`phrase_diff`: every number from git); where warmth matters the smart model
  composes from facts, with the digit guard, the delta-awareness and the
  streaming intact. The **speech decision** turned out to belong here too —
  `speak` / `spoken` / `silent` as a column of the phrase table — which is
  what let `handle()`'s two bespoke branches (`read` and `silence`) go.

Net effect on the click path: **zero LLM calls**. Net effect on the voice path:
one fewer failure mode (a router that mis-shapes an argument now fails schema
validation and asks, rather than fuzzily hitting the wrong job).

---

## 4. Execution plan

Five phases. Each is independently shippable and independently revertible;
after each, `scripts/validate-ignis.sh` and `scripts/validate-web.sh` must be
green.

### Phase 0 — the contract (docs only)

Write `docs/command-protocol.md`: every op, its args, its result shape, its
confirm class, which callers may invoke it, and the guards it enforces. Follow
the house rule from `docs/web-protocol.md:5` — *change it here first, never in
one component only*. Cross-check the op list against `INTENTS`, `main()`'s
verbs, `AGENT_OPS` and the CLI docstring, and record the drift found (there is
some) as the first thing the generated catalog fixes.

*Output:* one doc. No code. Reviewable in isolation, which is the point.

### Phase 1 — `scripts/ignis_ops.py` (the refactor with an oracle)

Registry, arg schemas, `Ok`/`Err`, confirm tokens, guards. Implement each op by
**moving the mutation body out of its `do_*`**, leaving `do_*` as
resolve → `execute()` → phrase. Zero behaviour change is the acceptance
criterion, and the existing suites are the oracle — they assert on prose, and
the prose does not move in this phase.

Order (safest first, so the pattern is proven before it touches the dangerous
ops): `job.focus`, `job.stop`, `session.private`, `session.dismiss` (all four
already have exact-id verbs) → `projects.list`, `voicemode.set`,
`speech.cancel`, `status.facts`, `agents.snapshot` → `job.diff`, `job.read`,
`session.read` → `job.send`, `session.send`, `reminder.*` → `job.dispatch`,
`job.undo`, `confirm.redeem` last, because those three are the ones that can
spawn a `bypassPermissions` process or delete files.

*Risk:* this is the phase that touches ~1500 lines of the most hardened code in
the repo. Mitigation: no behaviour change, one op per commit, suite green each
time. **Do not** change the confirm rules and the privacy guards in the same
commit that moves them.

### Phase 2 — CLI surface + introspection — **built 2026-08-07**

`ignis-ctl.py op <name> --json '{…}'`, `ignis-ctl.py ops` (the catalog),
`ignis-ctl.py plan "<utterance>"`. Every existing verb kept as a thin alias
for one release — `agentspeak`, `ignis-job.sh`, `hush.sh`, the hooks,
`ignis-web.py` and both validation suites all shell out to them, and
`cli-verbs-and-help` now asserts all twenty-two are still registered.
`docs/command-protocol.md` §4.1 is the built surface; two things it says are
worth carrying here because this section implies otherwise:

- **`plan` does NOT bind, and could not.** "bind, don't execute" needs
  `bind()`, which is Phase 4 — the resolvers are still inside the `do_*`
  wrappers. `plan` routes, names the ops that intent can reach, and reports
  `op: null, args: null, partial: true`. Building the resolver here to make
  the sentence above true would have been Phase 4 done quietly and badly.
- The op verbs needed three options this plan did not mention, and one of
  them is load-bearing: `--confirm <id>`, without which the CLI can arm an
  elevation and never redeem one, and the redeem-by-re-execute route is where
  `perm: "full"` is granted (§5.4). Also `--caller` (so the `confirm.redeem`
  voice refusal is assertable) and `--speak` (opt-in, never default).

Op-level assertions added to `validate-ignis.sh` — fifteen, and the suite went
89 → 104 with nothing removed: `job.stop` on a nonexistent id `Err`s and the
fuzzy verb beside it still guesses (the contrast is the guarantee); a
`confirm="token"` op arms and does not execute; a mismatched token refuses
*without consuming*; the generated catalog omits `confirm.redeem` from the
voice view; every op's schema round-trips. These are stable in a way prose
assertions are not. Phase 5 is where the suite starts *shrinking* — nothing
was deleted here, deliberately, because a test that has not yet been
superseded by a better one is just a test.

### Phase 3 — the page onto ops

Split in two on contact, and the split is worth keeping: **3a is the server,
3b is the page**, and 3a is shippable on its own because the old messages keep
working unchanged.

**Phase 3a — built 2026-08-07.** `{"t":"op"}` / `{"t":"op-result"}` on the
WebSocket, the five `agent-op` actions migrated onto ops with `agent-op` kept
as an alias, `docs/web-protocol.md` §3.2 amended and §3.3 added. The ops
execute **in `ignis-web.py`'s own process** — `ignis_ops` is stdlib-only, so
the venv python imports the same file the controller does — which is what
makes `ctx.caller == "ui"` true for the first time, and what removes two
process spawns from every click. The in-memory row confirm store
(`hub.agent_confirms`) and the `Ctx.confirmed` escape hatch it forced into
existence are both gone; row confirmations are the op layer's on-disk
records, so a server restart no longer disarms one the user is holding.
The legacy `pending.json` singleton stays, because the elevation button that
redeems through it is UI and therefore 3b's.

**Phase 3b — built 2026-08-07.** The page's own controls, which are what this
layer was built to make possible: per-row **focus / stop / read / diff / undo /
send** on a job and **private / read / send / dismiss** on a session, a dispatch
form (agent · project · instruction · elevated), a reminders panel, a voicemode
toggle, a projects list. The composer stays — for chat and for anything not worth
a button — but the row-prefill hack of §1.1 is **gone**: `jobAddress` and
`sessionAddress` are deleted, and a row carries an id into an op.

The controls are built from `{"t":"ops"}`, so the page holds no copy of any
argument schema: the agent picker is `job.dispatch`'s enum, the reminder field's
range is `reminder.create`'s `seconds` (`clamp` included), and a control whose op
is absent from the catalogue is not drawn at all.

Confirmations render from the op result's structured `summary` instead of from two
bespoke message types, and **the legacy `pending.json` singleton is gone**. That
was the risky half and it had to move as one piece: the store held the untracked
list an undo deletes from, so deleting the store while `do_confirm_id` still read
it would have left an armed undo deleting nothing, and deleting the redeem route
while the store remained would have left an armed elevation unredeemable. So
`set_pending`, `pending_token`, `do_confirm_id`, `_confirm_undo`, `read_pending`,
the `confirm-id`/`pending-id` verbs and `{"t":"confirm"}` went together. What
replaced them is `docs/web-protocol.md` §3.5: the server lists the armed records
and the page redeems one by **re-sending its op with the token** — never through
`confirm.redeem`, which would silently downgrade the grant it exists to make
(`docs/command-protocol.md` §5.4). `do_confirm()`, the spoken refusal, is
untouched and stays for ever.

### Phase 4 — the voice path onto ops — **built 2026-08-07**

Generated router schema, `bind()`, `phrase()`, and `handle()`'s if-chain over
`INTENTS` is a table lookup. `chat` stays the fallback — and is *named in the
generated enum* rather than left to one, because a model with no word for "the
user said hello" reaches for the nearest op instead. `plan` dropped its
`partial` marker and is the primary test surface it was meant to be:
utterance → bound invocation, asserted without dispatching anything.

`INTENTS` and `INTENT_OPS` survive as **labels**, not decisions: every reader
of a routed dict has always keyed on `intent`, so `route()` still reports one,
derived from `INTENT_OPS` so it cannot disagree with the ops. Nothing
dispatches on it.

Two deferred decisions came due with it and both are recorded in the contract
rather than taken silently:

- **`do_read`'s bespoke early return is gone**, with the speaking it existed
  to deduplicate — the two had to move together, and did
  (`docs/command-protocol.md` §2.5).
- **`set_focus` is NOT gated on `ctx.caller == "voice"`** (§2.4). The
  proposal assumed a page render; what the page actually does is *click a
  named row*, which is the user acting on a task exactly as an utterance is.
  Focus is "the task the user last acted on", not a property of the
  transport, and the passive render the objection was about
  (`agents.snapshot`) never enters the op layer at all.

### Phase 5 — cleanup

Remove the aliases, delete the duplicated confirm machinery, regenerate the
docstring/catalog/protocol from the registry, update `AGENTS.md` (a "Command
layer" bullet under *Infrastructure*, and the Key Files table), and prune the
prose assertions the op assertions replaced.

---

## 5. Decisions worth making before Phase 1

1. **Ops module vs. more CLI verbs.** Recommend the module. The verbs already
   exist in ad-hoc form and are already drifting; the value is in the registry
   (one schema generating the router catalog, the UI capability list, the docs
   and the tests), which a pile of `elif`s in `main()` cannot give.
2. **Phase 4 scope.** Either the router keeps emitting today's intents and a
   table maps intent → op (small, reversible, keeps the tuned `ROUTER_PROMPT`
   untouched), or it emits ops directly (one fewer mapping, and new ops become
   speakable for free). Recommend **intents-first, ops-later**: ship Phases
   1–3, live with them, then cut the router over once the op set has settled.
   The UI determinism — the actual ask — lands in Phase 3 either way.

   *What happened:* the op set did settle across Phases 1–3, and Phase 4 cut
   the router over to ops. The intent table was **kept as a label** rather
   than deleted, which is the part this recommendation did not anticipate:
   `INTENT_OPS` is what `route()` derives the `intent` field from, so every
   existing reader keeps working and `plan` can still show what an intent
   *could* have reached beside the one op `bind()` chose. The tuned
   `ROUTER_PROMPT` did not survive untouched and could not — but it is now
   *generated*, so the next op costs no prompt edit at all. The one thing that
   needed care was density: the generated field help had to be as thick as the
   hand-written parentheticals it replaced, and a terser `text` cost a
   reminder its words inside one test run.
3. **`POST /op`.** Recommend deferring. Nothing needs it yet, and every new
   authenticated mutation route is surface area.

## 6. Invariants this must not break

- **Confirmation stays click-only.** Voice arms, never redeems
  (`ignis-ctl.py:101`, `:1234`). Phase 1 must not touch the rule while moving
  it; Phase 2 adds the assertion that the generated catalog omits it.
- **`is_private` fails closed.** A session that cannot be named is treated as
  private, because every caller is about to act on it.
- **Never silently default the dispatch project** (`ignis-ctl.py:1420`). This
  moves into `job.dispatch` as an `Err("project_required")`; `bind()` turns
  that into the clarifying question the voice path asks today.
- **Never guess from a click.** `load_job_exact` semantics become the default
  for every op.
- **No O_TRUNC from concurrent processes on this disk** (ntfs3). Op state
  writes stay tmp + `os.replace`; lock opens stay append-mode.
- **The controller subprocess must never be awaited on the event loop**
  (`docs/web-protocol.md:310`) — it speaks by POSTing back to this server.
  In-process op execution would sidestep that deadlock entirely, but
  `ignis-web.py` runs on the venv python and the controller is stdlib-only by
  design; keep the subprocess boundary and the thread pool unless that
  constraint is revisited deliberately.
- **Barge-in epoch and `--ttl` semantics** survive untouched: they belong to
  the speech path, which sits *after* `phrase()` and never inside an op.
