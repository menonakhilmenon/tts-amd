#!/usr/bin/env python3
"""The command layer: one home for every mutation Ignis can perform.

`ignis_ops.py` is to MUTATION what `ignis_agents.py` is to READING — the
single home, imported by everyone, copied by no one. The authoritative
contract is `docs/command-protocol.md`; this module implements it, and where
the two disagree the document is changed first (the house rule it inherits
from `docs/web-protocol.md:5`).

    execute(name, args, ctx)    the ONLY entry point. Validates against the
                                op's schema, checks the caller may invoke it,
                                logs the invocation, applies the confirm rule,
                                runs the body, returns the envelope.
    catalog(for_caller=None)    the registry as JSON — what the router prompt,
                                the page's capability list and `--help` are
                                generated from rather than maintained.

Every op returns exactly one shape and nothing else ever crosses the
boundary:

    {"ok": true,  "op": "job.stop", "data":  {...}}
    {"ok": false, "op": "job.stop", "error": {"code": ..., "message": ...}}

An op contains no prose, no speech, no LLM call, and never prints. It returns
facts; the caller decides whether any of them are spoken. Identities are
exact — an unknown id is an `Err`, never the nearest match, because the
fallback that helps a spoken "stop the clock task" would mean a button
labelled "stop task 7" stopping task 4 (`load_job_exact` below).

STDLIB ONLY, and that is load-bearing: `ignis-ctl.py` runs on the system
python and `ignis-web.py` on the venv python, so both import this file and
neither can bring a third-party dependency to it.

Standalone check (prints the catalogue):

    python3 scripts/ignis_ops.py
"""
import hashlib
import json
import os
import random
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ignis_agents  # noqa: E402  the one shared reader; ops never re-implement one

REPO = "/home/akhil/tts-amd"
VOICE = os.path.join(REPO, ".voice")
# Resolved here rather than imported from ignis-ctl.py for the same reason
# ignis_agents.py resolves them itself: this module is imported by BOTH
# processes, and a hyphenated filename is not importable anyway. The rules are
# the ones stated at ignis-ctl.py:49-62 — IGNIS_AGENTS_DIR redirects the
# mutable controller state, IGNIS_REGISTRY_ROOT redirects the machine-wide
# half, and validate-ignis.sh depends on both.
AGENTS_DIR = os.environ.get("IGNIS_AGENTS_DIR", os.path.join(VOICE, "agents"))
REG_ROOT = os.environ.get("IGNIS_REGISTRY_ROOT", os.path.join(VOICE, "agents"))
REG_DIR = os.path.join(REG_ROOT, "registry")
JOBS_DIR = os.path.join(AGENTS_DIR, "jobs")
PROJECTS_FILE = os.path.expanduser("~/.config/voicemode/projects")
FOCUS_FILE = os.path.join(AGENTS_DIR, "focus.json")
CONFIRM_DIR = os.path.join(AGENTS_DIR, "confirm")
LOG = os.path.join(VOICE, "ignis.log")
REGISTRY_SH = os.path.join(REPO, "scripts", "agent-registry.sh")
VOICEMODE_SH = os.path.join(REPO, "voicemode")
HUSH_SH = os.path.join(REPO, "scripts", "hush.sh")
EPOCH_FILE = os.path.join(VOICE, "speak-epoch")
REMIND_SH = os.path.join(REPO, "scripts", "ignis-remind.sh")
# Append-only, and never compacted in place: this disk is ntfs3 and the file
# is tiny. Dead entries are skipped on read, not rewritten (§5.5).
REMINDERS_FILE = os.path.join(AGENTS_DIR, "reminders.jsonl")
# The relay queue the global Stop hook drains. It follows IGNIS_REGISTRY_ROOT,
# NOT IGNIS_AGENTS_DIR, for the same reason the registry does (ignis-ctl.py:55):
# the inbox is machine-wide. Its consumer is the global Stop hook, which knows
# only the real path (claude-stop-hook.sh:14), and agent-registry.sh withdraws
# a marked session's file from $IGNIS_REGISTRY_ROOT/inbox (:401).
#
# It followed IGNIS_AGENTS_DIR until 2026-08-07, and all three agreed in
# production (both variables default to .voice/agents) — but in a SANDBOXED
# validation run the controller wrote to one directory and the suite looked in
# another that did not exist. `private-send-refused` asserts that a refused
# relay leaves no inbox file behind; `[ ! -e ]` against a directory nothing
# ever writes to cannot fail, so the half of that test the comment calls "the
# part that matters" was vacuous. One root, one inbox, and the assertion means
# something again.
INBOX_DIR = os.path.join(REG_ROOT, "inbox")
# agent-registry.sh remains the SOLE WRITER of the registry. Nothing in this
# module writes a registry record; the session ops shell out to it exactly as
# ignis-web.py's _run_agent_op did.
REGISTRY_TIMEOUT = 60

# Session ids are UUIDs and kinds are `claude`/`opencode`. Nothing reaches a
# subprocess argument list unvalidated even though there is no shell in the
# path — a session id with a slash in it would escape the registry's naming
# convention, which is a correctness problem before it is a security one.
# Deliberately NOT an enum on `kind`: today's `_agent_target_ok`
# (ignis-web.py:1299) accepts any matching kind, and narrowing it would be a
# behaviour change rather than a refactor. See docs/command-protocol.md §2.13.
AGENT_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")

CALLERS = ("cli", "ui", "voice")

# ------------------------------------------------------- the spoken vocabulary
#
# THE ROUTER IS NEVER ASKED TO PRODUCE AN EXACT IDENTITY, and Phase 4 makes
# that structural rather than a matter of prompt discipline.
#
# A model cannot know that "the clock task" is job 42, and one asked for a
# `job_id` will INVENT one — this codebase has scar tissue for exactly that
# (do_status' digit guard exists because the smart model padded one vague fact
# out to three invented task numbers). So the router's JSON schema is
# GENERATED, by `voice_schema()`, out of `voice_args` declarations below — and
# it is built from SPOKEN_SLOTS only, never from `args`. Every slot is a
# DESCRIPTION the model can honestly produce from the utterance; the exact
# argument it becomes is bind()'s to resolve.
#
# EXACT_TYPES names the argument types that identify a thing rather than
# describe one. `op()` refuses at import to let a spoken slot share a name with
# an argument of one of these types, so `job_id`, `session`, `project_dir`,
# `seconds`, `units` and `id` can never appear as a property of the router's
# schema — which is the guarantee, stated as a check rather than as a habit.

EXACT_TYPES = frozenset(("integer", "session", "path", "array", "object"))

# Declaration order is PROMPT order: the fields of an op are rendered in the
# order they appear here, so "agent, project, instruction, elevated" and
# "when, text" read the way the hand-written prompt they replaced did. A
# model reads a field list as a checklist, and a reshuffled one is a reworded
# prompt whether anyone meant it or not.
#
# `help` is the parenthetical each field gets in the generated prompt. It has
# to be as dense as the hand-written version was: dropping "null for a bare
# timer" from `text` cost the reminder its words within one test run.
SPOKEN_SLOTS = {
    "agent": {
        "type": ["string", "null"],
        "help": "which agent, null if the user did not say"},
    "project": {
        "type": ["string", "null"],
        "help": "the project/directory name mentioned, null if none"},
    "target": {
        "type": ["string", "null"],
        # Terse on purpose: eight ops carry this slot, so every word here is
        # paid for eight times in a prompt the router reads on every command.
        # The worked examples below it are where the density belongs.
        "help": "the user's own words for WHICH one, verbatim; null = the "
                "latest"},
    "instruction": {
        "type": ["string", "null"],
        "help": "the task, imperative"},
    "elevated": {
        "type": ["boolean", "null"],
        "help": "true ONLY if the user explicitly grants full/all "
                "permissions, e.g. \"with full permissions\""},
    "when": {
        "type": ["string", "null"],
        "help": "the time phrase VERBATIM, e.g. \"in 20 minutes\", "
                "\"at 6 pm\""},
    "text": {
        "type": ["string", "null"],
        "help": "what to say, null for a bare timer"},
    "setting": {
        "type": ["string", "null"], "enum": ["on", "off"],
        "help": "\"on\" or \"off\""},
}

# The closed error vocabulary of docs/command-protocol.md §1.2. Adding a code
# is a change to that document first.
ERROR_CODES = frozenset((
    "bad_args", "no_such_job", "no_such_session", "no_such_project",
    "project_required", "private_session", "needs_confirm", "not_running",
    "job_running", "missing_dir", "not_git", "has_commits", "too_broad",
    "nothing_to_do", "expired", "mismatch", "nothing_pending",
    "subprocess_failed", "timeout", "io_error",
))


# ------------------------------------------------------------------ plumbing

def _default_log(msg):
    try:
        os.makedirs(VOICE, exist_ok=True)
        try:
            # Rotate by rename, never truncate (ntfs3).
            if os.path.getsize(LOG) > 2_000_000:
                os.replace(LOG, LOG + ".1")
        except OSError:
            pass
        with open(LOG, "a") as f:
            f.write("[%s] %s\n" % (time.strftime("%F %T"), msg))
    except Exception:
        pass


def atomic_write_json(path, obj, logger=None):
    """All shared state goes through here: tmp + os.replace, never
    open("w") — concurrent O_TRUNC on this ntfs3 disk wedges the inode in
    unkillable D-state (2026-07-17/-18, and focus.json had two racing
    truncate-writers until 2026-07-21). Best-effort: state files are
    conveniences, a failed write logs and degrades, never crashes the handler
    mid-command.

    `ignis-ctl.py:atomic_write_json` delegates here so there is one
    implementation of the discipline this disk requires, not two."""
    logger = logger or _default_log
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = "%s.%d.tmp" % (path, os.getpid())
        try:
            with open(tmp, "x") as f:
                json.dump(obj, f)
            os.replace(tmp, path)
        except OSError:
            # Never strand the tmp: a leftover makes every later open("x")
            # fail (the 2026-07-20 stt-last.json lesson).
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except Exception as e:
        logger("state write failed for %s: %s" % (os.path.basename(path), e))


def job_path(job_id):
    return os.path.join(JOBS_DIR, "job-%d.json" % int(job_id))


def save_job(job):
    """One job record, written whole. Raises on failure, deliberately: a
    caller that has just spawned a process needs to know the record did not
    land, and `execute()` turns the exception into Err("io_error") rather than
    letting it cross the boundary.

    Per-process tmp name, same rule as agent-registry.sh: a fixed "<p>.tmp"
    means two writers for one job open the same path with O_TRUNC, which on
    this ntfs3 disk is the pattern that leaves a sized-but-empty file behind.
    Job records have several writers — ignis-job.sh, job.stop, the confirm
    path."""
    os.makedirs(JOBS_DIR, exist_ok=True)
    p = job_path(job["id"])
    tmp = "%s.%d.tmp" % (p, os.getpid())
    with open(tmp, "w") as f:
        json.dump(job, f, indent=1)
    os.replace(tmp, p)
    return p


def spawn_job(job, continue_text=None):
    """Write the record and hand it to `ignis-job.sh` in its own session.

    Detached on purpose (`start_new_session=True`): the controller is a
    short-lived process and the agent it starts outlives it. The runner is
    given the record's PATH rather than its contents, so there is exactly one
    copy of a job's state and it is the file.

    The .log is opened in APPEND mode and never truncated — ntfs3, §5.5 — and
    the handle is deliberately left to the child.

    It lives here rather than in ignis-ctl.py because it is a mutation, and
    `job.send` needs it now; `job.dispatch` needs it in Phase 1c."""
    path = save_job(job)
    args = [os.path.join(REPO, "scripts", "ignis-job.sh"), path]
    if continue_text is not None:
        args += ["continue", continue_text]
    logf = open(os.path.splitext(path)[0] + ".log", "a")
    subprocess.Popen(args, start_new_session=True, stdout=logf, stderr=logf,
                     stdin=subprocess.DEVNULL)


def load_job_exact(job_id):
    """One job by its literal id, or None. No fuzzy matching, ever.

    `resolve_job_target()` exists to interpret SPEECH: it takes "the clock
    task", scores it against project names, and falls through to an arbitrary
    job when nothing matches, because answering a voice command with the most
    plausible guess is better than answering it with silence. A CLICK has none
    of that ambiguity to resolve, and the same fallback that helps a spoken
    command would mean a button labelled "stop task 7" stopping task 4
    whenever task 7's record had just been retired.

    This is the general rule of the command layer, not a special case:
    docs/command-protocol.md §5.3. Fuzzy resolution happens in front of
    execute(), never inside it."""
    try:
        jid = int(job_id)
    except (TypeError, ValueError):
        return None
    try:
        with open(job_path(jid)) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def set_focus(job_id, logger=None):
    """Remember which task the conversation is currently about.

    Writes through atomic_write_json (tmp + os.replace, never open("w")):
    focus.json had two racing truncate-writers until 2026-07-21 and this disk
    is ntfs3."""
    try:
        job_id = int(job_id)
    except (TypeError, ValueError):
        return
    atomic_write_json(FOCUS_FILE, {"job_id": job_id, "ts": int(time.time())},
                      logger)


def load_jobs():
    """Every job record, newest activity first. The reader is ignis_agents';
    the DIRECTORY is ours to name, and it is resolved at this module's import
    from IGNIS_AGENTS_DIR so a sandboxed validation run cannot depend on when
    the shared module happened to be imported (ignis-ctl.py:923-928)."""
    return ignis_agents.load_jobs(JOBS_DIR)


def next_job_id():
    """The next task number. One more than the highest on record — never a
    count, so a deleted record cannot make two live tasks share an id."""
    return max([j["id"] for j in load_jobs()] or [0]) + 1


# Codenames for dispatched tasks — Ignis refers to each agent as a Final
# Fantasy character ("Prompto has finished") because "task 3" is miserable
# to say and to hear. "Cloud" is deliberately absent: STT/clarifier would
# tangle it with "claude"/"cloud". Numbers remain the canonical handle.
FF_NAMES = [
    "Noctis", "Gladiolus", "Prompto", "Lunafreya", "Aranea", "Cor", "Iris",
    "Tifa", "Aerith", "Barret", "Yuffie", "Vincent", "Squall", "Rinoa",
    "Quistis", "Zell", "Tidus", "Yuna", "Auron", "Wakka", "Lulu", "Rikku",
    "Terra", "Locke", "Celes", "Edgar", "Sabin", "Setzer", "Vivi", "Zidane",
    "Garnet", "Steiner", "Freya", "Balthier", "Fran", "Ashe", "Vaan",
    "Penelo", "Lightning", "Vanille", "Sazh", "Fang", "Hope", "Cecil",
    "Kain", "Rydia", "Bartz", "Faris", "Galuf",
]


def assign_name():
    """Pick a codename not used by any recent job.

    It lives here with `next_job_id` because naming a task is part of
    CREATING one, and `job.dispatch` is the only thing that may do that. Both
    read `load_jobs()` through this module's JOBS_DIR, so a sandboxed run
    numbers and names its jobs out of its own sandbox."""
    now = time.time()
    used = {j.get("name") for j in load_jobs()
            if j.get("name") and now - j.get("updated", 0) < 48 * 3600}
    avail = [n for n in FF_NAMES if n not in used]
    return random.choice(avail or FF_NAMES)


def load_registry():
    """Every session record. Same rule as load_jobs: shared reader, our
    directory — REG_DIR follows IGNIS_REGISTRY_ROOT, not IGNIS_AGENTS_DIR,
    because the registry is machine-wide."""
    return ignis_agents.load_registry(REG_DIR)


def load_projects(skip_private=False):
    """name -> dir, from the projects file plus wherever agents have worked.

    `skip_private` drops names LEARNED only from a private session's record.
    A project the user configured explicitly always survives: naming it in
    ~/.config/voicemode/projects is itself the statement that it is fine to
    know about. This matters for exactly one caller — the clarify prompt,
    which ships this dict to a cloud model — and it is deliberately not the
    default, because resolve_project() uses the same dict to turn a spoken
    name into a directory. Filtering there would mean marking a session
    private silently broke "dispatch to that project", which is a
    functional regression nobody asked for and would be baffling to debug.
    The leak is what leaves the machine, not what the dict contains.

    Which is why `projects.list` is the unfiltered view and the filtered one
    stays a plain function call in `clarify_parts()`: they are two different
    questions, and collapsing them costs a feature or leaks a name."""
    projects = {}  # name -> dir
    configured = set()
    if os.path.isfile(PROJECTS_FILE):
        for line in open(PROJECTS_FILE):
            line = line.strip()
            if line and "\t" in line and not line.startswith("#"):
                name, d = line.split("\t", 1)
                if os.path.isdir(d):
                    projects[name] = d
                    configured.add(name)
    # Learn from wherever agents have been seen working. Jobs are handled
    # separately from registry records and are never filtered: a job is a
    # task Ignis dispatched himself, it carries no `kind`, and is_private
    # fails closed — so asking it about a job record would answer "yes"
    # for every one of them and quietly empty the list.
    marks = ignis_agents.load_private() if skip_private else set()
    for rec in load_registry():
        d = rec.get("dir", "")
        if not d or not os.path.isdir(d):
            continue
        name = os.path.basename(d.rstrip("/"))
        # A project seen in a private session AND a public one survives:
        # skipping a record never removes a name another record supplies.
        if (skip_private and name not in configured
                and ignis_agents.is_private(rec.get("kind"),
                                            rec.get("session_id"), marks)):
            continue
        projects.setdefault(name, d)
    for job in load_jobs():
        d = job.get("dir", "")
        if d and os.path.isdir(d):
            projects.setdefault(os.path.basename(d.rstrip("/")), d)
    return projects


def active_reminders():
    """Pending reminders, soonest first: ledger records whose transient timer
    still exists.

    The reader half of the reminder ops, and a plain function as well as an
    op because `reminder.cancel`'s bind() needs the same list to match spoken
    words against ("cancel the stretch reminder") before it can name a unit.

    The jsonl is append-only (ntfs3, §5.5); dead entries are skipped rather
    than rewritten, and the file is tiny — no compaction, ever."""
    recs = []
    try:
        seen = set()
        for line in open(REMINDERS_FILE):
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("unit") and r["unit"] not in seen:
                seen.add(r["unit"])
                recs.append(r)
    except OSError:
        return []
    out = []
    for r in recs:
        if r.get("due", 0) < time.time() - 5:
            continue
        try:
            st = subprocess.run(
                ["systemctl", "--user", "is-active", r["unit"] + ".timer"],
                capture_output=True, text=True, timeout=5)
            if st.stdout.strip() in ("active", "activating"):
                out.append(r)
        except Exception:                                        # noqa: BLE001
            pass
    return sorted(out, key=lambda r: r.get("due", 0))


def find_session(kind, session_id):
    """One registry record by its EXACT identity, or None.

    The session counterpart of load_job_exact, and exact for the same reason:
    `_match_session()` in the controller scores spoken words against project
    names and falls through to the newest session when nothing matches, which
    is right for "what did the tts-amd one say" and wrong for anything a
    button or a schema produced."""
    for rec in load_registry():
        if rec.get("kind") == kind and rec.get("session_id") == session_id:
            return rec
    return None


# ------------------------------------------------------------- fact wording
#
# `status.facts` is the one op whose `data` is a list of English sentences,
# and docs/command-protocol.md §2.1 declares it so on purpose: the facts ARE
# the strings the report prompt is fed, and a spoken report composed from
# anything else would be a different report. So the three helpers that word a
# fact live here with it. Everything ABOVE the fact — the three-sentence
# report, the digit guard, the delta against the last one — stays in
# `do_status`, which is phrase(), not an op.

def job_label(j):
    return "%s (task %d)" % (j["name"], j["id"]) if j.get("name") \
        else "task %d" % j["id"]


def fuzzy_age(seconds):
    """'about 25 minutes ago' — a human rounds; exact minute counts read
    as machine ('concluded twenty-three minutes prior')."""
    m = seconds / 60.0
    if m < 2:
        return "moments ago"
    if m < 10:
        return "a few minutes ago"
    if m < 35:
        return "about %d minutes ago" % (5 * round(m / 5))
    if m < 90:
        return "about an hour ago"
    return "about %d hours ago" % max(2, round(m / 60.0))


def fuzzy_span(seconds):
    m = seconds / 60.0
    if m < 2:
        return "a minute or so"
    if m < 10:
        return "a few minutes"
    if m < 35:
        return "about %d minutes" % (5 * round(m / 5))
    if m < 90:
        return "about an hour"
    return "about %d hours" % max(2, round(m / 60.0))


# ------------------------------------------------------------------- results

class Ok(object):
    """Facts, never prose. `execute()` stamps the op name on the way out."""

    __slots__ = ("data",)

    def __init__(self, **data):
        self.data = data


class Err(object):
    """A refusal with a code from the closed vocabulary (§1.2).

    `message` is a short English DIAGNOSTIC for the log and the CLI — the one
    place prose is tolerated — and `phrase()` must not read it: a spoken reply
    is composed from `code` and the structured fields, so that changing a
    diagnostic never changes what Ignis says. Every other keyword becomes a
    structured detail. Put the fact in a field, not in the sentence."""

    __slots__ = ("code", "message", "fields")

    def __init__(self, code, message=None, **fields):
        self.code = code
        self.message = message or code
        self.fields = fields


def envelope(name, result, extra=None):
    """One Ok/Err as the §1.1 wire shape. PUBLIC, and it has to be: a
    transport that gates an op on its own behalf (the board's `stop` button —
    §2.9, where the op holds the weaker class and the UI arms explicitly)
    produces refusals that never passed through `execute()`, and they must be
    the same shape as the ones that did. One implementation of the envelope,
    or `{"t":"op-result"}` grows a second dialect nobody can test."""
    if isinstance(result, Ok):
        env = {"ok": True, "op": name, "data": result.data}
    else:
        err = {"code": result.code, "message": result.message}
        err.update(result.fields)
        env = {"ok": False, "op": name, "error": err}
    if extra:
        env.update(extra)
    return env


class Ctx(object):
    """Who is asking, and how to say so in the log.

    `caller` is one of cli/ui/voice and is checked against the op's caller
    flags before the body runs.

    THERE IS NO `confirmed` ESCAPE HATCH ANY MORE, and its removal is the
    point of Phase 3. Phase 1a added one because ignis-web.py kept its row
    confirmations in a second store (`hub.agent_confirms`, in memory) and
    redeemed them in `on_text` before the op was ever reached, so an op that
    armed a token of its own would have double-gated every dismiss. Phase 3
    put the page's row actions on THIS store, deleted the in-memory one, and
    with it the only thing that ever set this flag.

    Nothing may bring it back. A flag that says "some other code already took
    the confirmation" is indistinguishable, at the point execute() reads it,
    from a caller asserting its own permission — and it skipped the branch
    that hands `captured` to a body, which is the only thing standing between
    `elevated: true` and `perm: "full"` (§5.4). A transport that gates an op
    the op layer does not gate arms and redeems a REAL record through arm()
    and take(); see §2.9 and ignis-web.py's `UI_CONFIRM_OPS`."""

    __slots__ = ("caller", "invocation", "log")

    def __init__(self, caller="cli", invocation=None, logger=None):
        self.caller = caller if caller in CALLERS else "cli"
        self.invocation = invocation
        self.log = logger or _default_log


# ------------------------------------------------------------------ registry

class _Op(object):
    __slots__ = ("name", "fn", "args", "mutates", "confirm", "ttl",
                 "confirm_if", "confirm_when", "prepare", "private_guard",
                 "speech", "voice_args", "cli", "ui", "voice")

    def __init__(self, **kw):
        for k in self.__slots__:
            setattr(self, k, kw.get(k))

    def confirm_class(self, args):
        """"none" or "token" for THIS invocation.

        Two ops in the catalogue are gated on an argument rather than
        outright — `session.private` asks only when turning privacy OFF, and
        `job.dispatch`/`job.send` only when `elevated` — so the class cannot
        be a bare constant on the registration."""
        if self.confirm != "token":
            return "none"
        if self.confirm_if is not None and not self.confirm_if(args):
            return "none"
        return "token"


REGISTRY = {}


def op(name, args=None, mutates=False, confirm="none", ttl=None,
       confirm_if=None, confirm_when=None, prepare=None,
       private_guard=False, speech="", voice_args=None,
       cli=True, ui=True, voice=False):
    """Declare one op. See docs/command-protocol.md §1.4.

    args          JSON-Schema-shaped, restricted to the types in _coerce().
                  Validated by the dispatcher BEFORE the body runs, so no op
                  body checks its own types.
    confirm       "none" | "token"; `ttl` (seconds) is required iff "token".
    confirm_if    optional callable(args) -> bool, for ops that are gated on
                  an argument rather than outright.
    confirm_when  a short label for the catalogue, e.g. "when `on` is false".
    prepare       optional callable(ctx, **args) -> Err | {"captured": {...},
                  "summary": {...}}. Run at ARM time on a confirm="token" op.
                  This is what makes `job.undo` expressible: it must delete
                  exactly the untracked files it saw when it armed, so the
                  record carries captured state and the token covers it
                  (§3.2). Unused by the ops moved in Phase 1a; it exists so
                  Phase 1c does not have to invent it under pressure.
    private_guard declared PER OP, never blanket. is_private() fails closed on
                  a record it cannot name, and job records carry no `kind` —
                  so a blanket check in execute() would refuse every `job.*`
                  op. That trap already emptied the project list once
                  (ignis-ctl.py:993-996). §5.1.
    speech        what the router's catalogue tells Ignis this op does.
    voice_args    {spoken slot -> the exact argument bind() resolves it into}.
                  This is what the router's schema is GENERATED from, and the
                  slot names come from SPOKEN_SLOTS — a closed vocabulary of
                  DESCRIPTIONS. A slot may share a name with a describable
                  argument (`instruction`, `agent`, `elevated`, `text`) and
                  may NEVER share one with an argument of an EXACT type; that
                  is checked here, at import, so no `job_id`, `session`,
                  `project_dir`, `seconds` or `units` can reach the schema a
                  model answers.
    cli/ui/voice  who may invoke it. `voice` is set exactly where an intent
                  exists today; widening it is a deliberate later decision,
                  not a side effect of a refactor.
    """
    if confirm not in ("none", "token"):
        raise ValueError("confirm must be none|token, not %r" % confirm)
    if confirm == "token" and not ttl:
        raise ValueError("confirm=token needs a ttl (%s)" % name)
    voice_args = dict(voice_args or {})
    if voice_args and not voice:
        raise ValueError("%s declares voice_args but is not speakable" % name)
    for slot, arg in voice_args.items():
        if slot not in SPOKEN_SLOTS:
            raise ValueError("%s: %r is not a spoken slot" % (name, slot))
        if arg not in (args or {}):
            raise ValueError("%s: slot %r binds to no argument %r"
                             % (name, slot, arg))
        # THE STRUCTURAL RULE. A slot whose name is also an exact argument's
        # would put that argument's name in front of the model, which is the
        # one thing the generated schema exists to make impossible.
        declared = (args or {}).get(slot)
        if declared and declared.get("type", "string") in EXACT_TYPES:
            raise ValueError("%s: spoken slot %r names an exact argument"
                             % (name, slot))
    if voice:
        # A speakable op whose required argument nothing binds is unreachable
        # by voice: bind() would have to invent it, which is the failure this
        # whole layer exists to prevent. Caught at import, not at the mic.
        bound = set(voice_args.values())
        for key, aspec in (args or {}).items():
            if aspec.get("required") and key not in bound:
                raise ValueError("%s is speakable but nothing binds its "
                                 "required argument %r" % (name, key))
    # The guard acts on a SESSION and there is nothing else it could ask
    # about: is_private() fails closed on anything it cannot name, so an op
    # that declared the flag without a `session` argument would refuse every
    # call. Caught here, at import, rather than at the first invocation.
    if private_guard and "session" not in (args or {}):
        raise ValueError("private_guard needs a `session` argument (%s)" % name)

    def deco(fn):
        REGISTRY[name] = _Op(name=name, fn=fn, args=args or {},
                             mutates=mutates, confirm=confirm, ttl=ttl,
                             confirm_if=confirm_if, confirm_when=confirm_when,
                             prepare=prepare, private_guard=private_guard,
                             speech=speech, voice_args=voice_args,
                             cli=cli, ui=ui, voice=voice)
        return fn
    return deco


def catalog(for_caller=None):
    """The registry as JSON. Omits every op the given caller may not invoke —
    which is how `voice=False` on `confirm.redeem` becomes a filter in one
    function rather than a habit spread over a prompt (§3.4)."""
    out = {}
    for name, spec in sorted(REGISTRY.items()):
        if for_caller and not getattr(spec, for_caller, False):
            continue
        out[name] = {"args": spec.args, "mutates": spec.mutates,
                     "confirm": spec.confirm, "ttl": spec.ttl,
                     "confirm_when": spec.confirm_when,
                     "speech": spec.speech, "voice_args": spec.voice_args,
                     "callers": [c for c in CALLERS if getattr(spec, c)]}
    return out


def voice_fields(name):
    """[(slot, arg)] for one op, in SPOKEN_SLOTS declaration order — which is
    prompt order (see the note there)."""
    declared = REGISTRY[name].voice_args or {}
    return [(slot, declared[slot]) for slot in SPOKEN_SLOTS
            if slot in declared]


def voice_schema(extra_ops=()):
    """The router's JSON schema, GENERATED from catalog("voice").

    Adding an op makes it speakable without touching a prompt, an enum and an
    if-chain — that is the "same commands" half of the command layer's goal.
    What it must never do is let the model name a thing:

    * `op` is an enum of the voice catalogue, so a `voice=False` op cannot be
      emitted. `confirm.redeem` is the one that matters and it is stronger
      than "route() happens not to produce it" (§3.4).
    * every other property comes from SPOKEN_SLOTS via `voice_args`, never
      from `args`, and `op()` has already refused at import to let a slot
      share a name with an argument of an EXACT type. So the schema a model
      answers has no `job_id` in it to invent.
    * enums are inherited from the bound argument where it declares one, so
      the agent list is `job.dispatch`'s and cannot drift from it.

    `extra_ops` are the verbs the voice path answers that are deliberately NOT
    ops — `chat` and `confirm` (§0.2, §3.4). They are the caller's to name;
    this module has no opinion about them beyond putting them in the enum."""
    props = {"op": {"type": "string",
                    "enum": sorted(catalog("voice")) + sorted(extra_ops)}}
    for name in sorted(REGISTRY):
        spec = REGISTRY[name]
        if not spec.voice:
            continue
        for slot, arg in voice_fields(name):
            shape = {k: v for k, v in SPOKEN_SLOTS[slot].items()
                     if k != "help"}
            declared = spec.args.get(arg) or {}
            if declared.get("type") == "string" and declared.get("enum"):
                shape["enum"] = list(declared["enum"])
            prev = props.get(slot)
            if prev is not None and prev.get("enum") and shape.get("enum"):
                shape["enum"] = sorted(set(prev["enum"]) | set(shape["enum"]))
            if shape.get("enum"):
                shape["enum"] = [v for v in shape["enum"] if v is not None]
                shape["enum"].append(None)
            props[slot] = shape
    return {"type": "object", "properties": props, "required": ["op"]}


# ---------------------------------------------------------- schema validation

def _coerce(key, spec, value):
    """One argument, coerced to its declared type or an Err.

    Coercion is by the schema and never by guess: an `--arg job_id=7` from a
    shell caller becomes the integer 7, and `job_id=seven` becomes bad_args
    rather than anything at all."""
    typ = spec.get("type", "string")
    if typ == "integer":
        if isinstance(value, bool):
            return Err("bad_args", "%s must be an integer" % key, arg=key)
        if isinstance(value, int):
            iv = value
        else:
            try:
                iv = int(str(value).strip())
            except (TypeError, ValueError):
                return Err("bad_args", "%s must be an integer" % key, arg=key)
        lo, hi = spec.get("minimum"), spec.get("maximum")
        if spec.get("clamp"):
            if lo is not None:
                iv = max(lo, iv)
            if hi is not None:
                iv = min(hi, iv)
        elif (lo is not None and iv < lo) or (hi is not None and iv > hi):
            return Err("bad_args", "%s is out of range" % key, arg=key)
        return iv
    if typ == "boolean":
        if isinstance(value, bool):
            return value
        if isinstance(value, int):
            return bool(value)
        s = str(value).strip().lower()
        if s in ("true", "1", "on", "yes"):
            return True
        if s in ("false", "0", "off", "no"):
            return False
        return Err("bad_args", "%s must be a boolean" % key, arg=key)
    if typ == "string":
        if not isinstance(value, str):
            return Err("bad_args", "%s must be a string" % key, arg=key)
        if spec.get("enum") and value not in spec["enum"]:
            return Err("bad_args", "%s is not one of %s"
                       % (key, "/".join(spec["enum"])), arg=key)
        if spec.get("minLength") and len(value.strip()) < spec["minLength"]:
            return Err("bad_args", "%s must not be empty" % key, arg=key)
        return value
    if typ == "session":
        # The exact identity of a session: {"kind": ..., "id": ...}. Both
        # halves are validated here so no op body checks them and no caller
        # can forget to.
        if not isinstance(value, dict):
            return Err("bad_args", "%s must be {kind, id}" % key, arg=key)
        kind, ident = value.get("kind"), value.get("id")
        if not (isinstance(kind, str) and AGENT_ID_RE.match(kind)
                and isinstance(ident, str) and AGENT_ID_RE.match(ident)):
            return Err("bad_args", "%s has no usable kind/id" % key, arg=key)
        # A JOB IS NOT A SESSION (§5.1, §5.3 / drift #23). `kind` stays a
        # regex rather than an enum on purpose — narrowing it to
        # claude|opencode would newly refuse things the board can send today
        # — but this ONE value is refused, because it is the value that was
        # already going wrong: `{"op":"private-on","kind":"job","id":"42"}`
        # reached agent-registry.sh and wrote a privacy mark literally named
        # `job-42`, marking nothing and unmarkable afterwards. Neither
        # `session.private` nor `session.dismiss` looks its target up (both
        # are deliberately idempotent and both must work on records the
        # registry has already retired), so nothing downstream would ever
        # have caught it. Refused here, once, for every transport.
        if kind == "job":
            return Err("bad_args", "%s: a job is not a session" % key,
                       arg=key)
        return {"kind": kind, "id": ident}
    if typ == "path":
        if not isinstance(value, str) or not value:
            return Err("bad_args", "%s must be a path" % key, arg=key)
        return value
    if typ in ("object", "array"):
        want = dict if typ == "object" else list
        if not isinstance(value, want):
            return Err("bad_args", "%s must be a %s" % (key, typ), arg=key)
        if typ == "array":
            # `minItems` and a per-element `items` schema, so an op that
            # takes a list of identities (reminder.cancel's unit names) does
            # not check element types in its own body — the one rule the
            # dispatcher exists to keep out of the ops.
            if len(value) < spec.get("minItems", 0):
                return Err("bad_args", "%s must not be empty" % key, arg=key)
            item = spec.get("items")
            if item:
                items = []
                for v in value:
                    got = _coerce(key, item, v)
                    if isinstance(got, Err):
                        return got
                    items.append(got)
                return items
        return value
    return Err("bad_args", "%s has an unknown declared type %r" % (key, typ),
               arg=key)


def coerce_args(name, args):
    """The bound arguments of one op, or an `Err` — WITHOUT running it.

    Exists for the transports that must gate an op before `execute()` sees it
    (§2.9: `job.stop` is `confirm="none"` at the op layer and gated by the
    board, so the server arms the token itself). Two things make it necessary
    rather than convenient:

    * A confirm token is derived from the args, so the dict armed on the first
      click and the dict checked on the second must be the SAME dict. A page
      that sends `{"job_id": "42"}` once and `{"job_id": 42}` the next time
      would otherwise arm a token it could never redeem.
    * A gate that ran before validation would arm a button for arguments that
      turn out to be nonsense, and answer the second click with `bad_args`
      after the user had already agreed to it.

    It is the same `_validate` `execute()` runs, so there is one schema check
    and not a transport's approximation of one."""
    spec = REGISTRY.get(name)
    if spec is None:
        return Err("bad_args", "no such op %r" % name, op_name=name)
    return _validate(spec, args)


def _validate(spec, args):
    args = args or {}
    if not isinstance(args, dict):
        return Err("bad_args", "arguments must be an object")
    unknown = sorted(set(args) - set(spec.args))
    if unknown:
        return Err("bad_args", "unknown argument %r" % unknown[0],
                   arg=unknown[0])
    out = {}
    for key, aspec in spec.args.items():
        if key not in args or args[key] is None:
            if aspec.get("required"):
                return Err("bad_args", "missing required argument %r" % key,
                           arg=key)
            out[key] = aspec.get("default")
            continue
        got = _coerce(key, aspec, args[key])
        if isinstance(got, Err):
            return got
        out[key] = got
    return out


# ---------------------------------------------------- confirmation, one store

def canonical_json(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      default=str)


def confirm_id(name, args, captured, expires):
    """The token, derived from the request itself (§3.3).

    Three properties do the security work and none of them needs a secret:

    * It is not a phrase. STT cannot produce "job.undo:9f2c1a04d3b7e6f1", so
      the room cannot confirm anything however clean the audio is.
    * It changes whenever the request does, so a click on a stale button — an
      expired request, or one superseded by a newer one — cannot confirm the
      request that replaced it.
    * It binds the op to the target: a token armed for stop/task 7 cannot
      execute dismiss/task 7, and that falls out of the derivation rather
      than being a second compare in a second place.
    """
    blob = canonical_json([name, args, captured or {}, expires])
    return "%s:%s" % (name, hashlib.sha256(blob.encode()).hexdigest()[:16])


def _confirm_path(cid):
    # The id carries a ':' and this disk is ntfs3, where ':' in a filename is
    # the alternate-data-stream separator. The id keeps its colon; the
    # FILENAME does not.
    safe = re.sub(r"[^A-Za-z0-9._-]", "-", cid)
    return os.path.join(CONFIRM_DIR, safe + ".json")


def _sweep_confirms(now=None):
    """Opportunistic, on every read. There are never more than a handful."""
    now = now or time.time()
    try:
        names = os.listdir(CONFIRM_DIR)
    except OSError:
        return
    for n in names:
        if not n.endswith(".json"):
            continue
        p = os.path.join(CONFIRM_DIR, n)
        try:
            with open(p) as fh:
                if json.load(fh).get("expires", 0) > now:
                    continue
        except (OSError, ValueError):
            pass
        try:
            os.unlink(p)
        except OSError:
            pass


def arm(name, args, ctx, captured=None, summary=None, ttl=None):
    """Write one confirm record and return the {id, summary, ttl, expires}
    block that rides alongside Err("needs_confirm").

    MANY, not one. The legacy `pending.json` singleton this replaced
    overwrote, so arming a second elevation silently discarded the first; the
    board can legitimately have several rows armed at once. Keyed by id, each
    with its own expiry. On disk rather than in memory so the CLI and the
    server agree, and so a web-server restart does not silently disarm a
    confirmation the user is holding.

    THE SUMMARY IS STORED, and Phase 3b is why. Arming and clicking need not
    happen in the same process at all: a spoken "undo task three" arms from
    `ignis-ctl.py` and the button that redeems it is in a browser talking to
    `ignis-web.py`, which has to render the question from the record alone.
    Re-deriving it there would mean a second copy of every op's idea of what
    it is about to do. It is outside the token derivation (§3.3) on purpose —
    it is what the record SAYS, not what it DOES, and binding a click to a
    sentence rather than to (op, args, captured) would refuse a redemption
    over a reworded label."""
    _sweep_confirms()
    ttl = int(ttl or REGISTRY[name].ttl or 120)
    expires = int(time.time()) + ttl
    cid = confirm_id(name, args, captured, expires)
    block = {"id": cid, "summary": summary if summary is not None else args,
             "ttl": ttl, "expires": expires}
    rec = {"id": cid, "op": name, "args": args, "captured": captured or {},
           "summary": block["summary"], "ttl": ttl,
           "expires": expires, "armed_by": ctx.caller, "ts": int(time.time())}
    atomic_write_json(_confirm_path(cid), rec, ctx.log)
    return block


def read_confirm(cid):
    """The armed record, or None. Never consumes."""
    if not cid:
        return None
    try:
        with open(_confirm_path(cid)) as fh:
            rec = json.load(fh)
    except (OSError, ValueError):
        return None
    if rec.get("id") != cid:
        return None
    return rec


def take(cid, name=None, args=None):
    """Redeem a confirmation. Returns (record, Err).

    Consumed on success or expiry, NEVER on a mismatch. Popping the record
    first and validating afterwards is the obvious shape and it is wrong: a
    single malformed message would silently disarm a confirmation the user is
    holding, and their next — correct — click would come back "that
    confirmation has expired", with nothing having happened and no way to tell
    why. Refusing without consuming means the wrong request is rejected and
    the right one still works; the TTL bounds it either way (§3.5).

    THE RECORD IS READ BEFORE THE SWEEP, and the order is the whole reason
    `expired` is distinguishable from `nothing_pending`. Sweeping first
    deletes the very record the caller is asking about and then answers
    "nothing was armed" — which is true afterwards and useless to the person
    holding the button, who needs to be told the window closed so they know
    to say it again. `do_confirm_id` has always drawn that distinction
    (ignis-ctl.py:1252) and `validate-ignis.sh` (confirm-lapse) asserts it;
    §1.2 and §3.5 require the same of this store."""
    rec = read_confirm(cid)
    _sweep_confirms()
    if rec is None:
        return None, Err("nothing_pending", "no confirmation armed under that id",
                         id=cid)
    if name is not None and rec.get("op") != name:
        return None, Err("mismatch", "that confirmation was for something else",
                         id=cid, armed_for=rec.get("op"))
    if args is not None and rec.get("args") != args:
        return None, Err("mismatch", "that confirmation was for something else",
                         id=cid, armed_for=rec.get("op"))
    if rec.get("expires", 0) <= time.time():
        try:
            os.unlink(_confirm_path(cid))
        except OSError:
            pass
        return None, Err("expired", "that confirmation has expired", id=cid)
    try:
        os.unlink(_confirm_path(cid))
    except OSError:
        pass
    return rec, None


def pending_records():
    """Every unexpired confirm record, newest first.

    The one way to ask "what is armed" without holding a token. `ignis-web.py`
    renders a card per record so a confirmation armed by VOICE — which arms in
    the controller subprocess and can only ever be redeemed by a click — can
    be redeemed from the page that is looking at it. Without this the two
    processes could each arm and neither could show the other's.

    Read-only: it never consumes and never expires anything a caller was about
    to ask for; the sweep only drops records already past their window."""
    _sweep_confirms()
    out = []
    try:
        names = [n for n in os.listdir(CONFIRM_DIR) if n.endswith(".json")]
    except OSError:
        return out
    now = time.time()
    for name in names:
        try:
            with open(os.path.join(CONFIRM_DIR, name)) as fh:
                rec = json.load(fh)
        except (OSError, ValueError):
            continue                     # mid-write, or corrupt; not ours to fix
        if isinstance(rec, dict) and rec.get("expires", 0) > now:
            out.append(rec)
    out.sort(key=lambda r: r.get("ts", 0), reverse=True)
    return out


def pending_any():
    """True while any unexpired confirmation awaits its click.

    What `do_confirm()` asks to tell "that one needs your hand, not your
    voice" from "there is nothing awaiting confirmation" — the two things a
    confirm-shaped utterance can truthfully be told (§3.4)."""
    return bool(pending_records())


# ---------------------------------------------------------------- dispatcher

_CLIP = ("instruction", "text", "prompt", "message")


def _loggable(args):
    out = {}
    for k, v in (args or {}).items():
        if k in _CLIP and isinstance(v, str) and len(v) > 120:
            v = v[:119] + "…"
        out[k] = v
    return out


def execute(name, args=None, ctx=None, confirm=None):
    """The only entry point. Returns the §1.1 envelope, never raises.

    Order matters and is fixed: validate the schema -> check the caller may
    invoke this op -> LOG THE INVOCATION -> apply the confirm rule -> run the
    body. The log comes before the body because a model's entire output is an
    op name and an argument dict; that dict is the audit trail, and it has to
    exist even when the op then crashes (§5.6)."""
    ctx = ctx or Ctx()
    spec = REGISTRY.get(name)
    if spec is None:
        return envelope(name, Err("bad_args", "no such op %r" % name,
                                   op_name=name))
    try:
        bound = _validate(spec, args)
        if isinstance(bound, Err):
            ctx.log("op %s from %s: %s" % (name, ctx.caller, bound.message))
            return envelope(name, bound)
        if not getattr(spec, ctx.caller, False):
            return envelope(name, Err(
                "bad_args", "%s may not be invoked from %s"
                % (name, ctx.caller), caller=ctx.caller))

        ctx.log("op %s from %s args=%s%s"
                % (name, ctx.caller,
                   canonical_json(_loggable(bound)),
                   " confirm=%s" % confirm if confirm else ""))

        # Declared per op, applied here. It runs BEFORE the confirm rule so
        # a refused session never arms a token the user would then be shown
        # a button for. It is not a blanket check and must never become one:
        # job records carry no `kind`, is_private() fails closed, so a
        # blanket guard would refuse every `job.*` op — the trap that already
        # emptied the project list once (§5.1).
        if spec.private_guard:
            refusal = guard_private(bound["session"], ctx)
            if refusal is not None:
                return envelope(name, refusal)

        record = None
        if spec.confirm_class(bound) == "token":
            if confirm:
                record, err = take(confirm, name, bound)
                if err is not None:
                    return envelope(name, err)
            else:
                captured, summary = {}, None
                if spec.prepare is not None:
                    prepared = spec.prepare(ctx, **bound)
                    if isinstance(prepared, Err):
                        return envelope(name, prepared)
                    captured = prepared.get("captured") or {}
                    summary = prepared.get("summary")
                block = arm(name, bound, ctx, captured, summary)
                return envelope(
                    name,
                    Err("needs_confirm", "%s needs a click" % name),
                    {"confirm": block})

        if record is not None and record.get("captured"):
            # Handed to bodies that armed captured state (job.undo). Nothing
            # in Phase 1a takes it; the kwarg is only passed when there is
            # something to pass.
            result = spec.fn(ctx, captured=record["captured"], **bound)
        else:
            result = spec.fn(ctx, **bound)
    except Exception as e:                                   # noqa: BLE001
        # No exceptions across the boundary: an op that raises is a bug, and
        # the dispatcher turns it into a refusal so a caller never has to
        # choose between a crash and a hang (§1.3.5).
        ctx.log("op %s raised: %r" % (name, e))
        return envelope(name, Err("io_error", "%s failed: %s" % (name, e)))
    if not isinstance(result, (Ok, Err)):
        ctx.log("op %s returned %r, not Ok/Err" % (name, type(result)))
        return envelope(name, Err("io_error", "%s returned nothing usable"
                                   % name))
    if isinstance(result, Err) and result.code not in ERROR_CODES:
        ctx.log("op %s used an undeclared error code %r" % (name, result.code))
    return envelope(name, result)


# ------------------------------------------------------------ shared guards

def guard_private(session, ctx=None):
    """Err("private_session") if the session carries the hands-off mark.

    Declared per op via `private_guard=True` and APPLIED BY execute() from
    that declaration — one line at the registration, one enforcement point,
    so it can be neither forgotten in a body nor read back out of one. What
    it must never become is a blanket check for everyone: is_private() fails
    closed on a record it cannot name, and job records carry no `kind`, so a
    check on every op would refuse every `job.*` op — the trap that already
    emptied the project list once (ignis-ctl.py:993-996).

    `session.private` and `session.dismiss` deliberately do NOT carry this
    guard: un-marking a private session is the one act that must still work
    on one, and dismissing a row the board already shows is what the board
    does today. §5.1 says "every session.* op" and is over-broad on both
    counts."""
    if ignis_agents.is_private(session.get("kind"), session.get("id")):
        return Err("private_session", "that session is private",
                   session=session)
    return None


def _registry_sh(ctx, *argv):
    """Shell out to agent-registry.sh, the SOLE WRITER of the registry.
    Returns None on success, an Err otherwise. Nothing here writes a registry
    record from Python."""
    cmd = ["bash", REGISTRY_SH] + [str(a) for a in argv]
    try:
        p = subprocess.run(cmd, timeout=REGISTRY_TIMEOUT,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except subprocess.TimeoutExpired:
        ctx.log("agent-registry.sh %s timed out" % argv[0])
        return Err("timeout", "agent-registry.sh %s exceeded %ds"
                   % (argv[0], REGISTRY_TIMEOUT))
    err = (p.stderr or b"").decode(errors="replace").strip()
    if err:
        ctx.log("agent-registry.sh %s stderr: %s" % (argv[0], err[:300]))
    if p.returncode != 0:
        return Err("subprocess_failed",
                   "agent-registry.sh %s exited %d" % (argv[0], p.returncode),
                   exit_code=p.returncode)
    return None


# --------------------------------------------------------------- the ops
#
# Phase 1a moves four. Each one already had an exact-id verb, which is why
# they went first: the pattern is proven on ops that already have the right
# semantics before it reaches the ones that can spawn a bypassPermissions
# process or delete files.


@op("job.focus",
    args={"job_id": {"type": "integer", "required": True}},
    mutates=True, confirm="none",
    speech="Make a task the one that vague references resolve to.",
    cli=True, ui=True, voice=False)          # no spoken intent for it today
def job_focus(ctx, job_id):
    """Focus is a CONVERSATIONAL notion — "the task we are talking about" —
    which is why this op exists at all: `focus-job` is a click, and a click
    naming task 7 must never land on task 4 because task 7 was just retired.
    Hence load_job_exact and no fallback."""
    job = load_job_exact(job_id)
    if job is None:
        return Err("no_such_job", "no job %s on record" % job_id,
                   job_id=job_id)
    set_focus(job["id"], ctx.log)
    return Ok(job_id=job["id"], name=job.get("name"))


@op("job.stop",
    args={"job_id": {"type": "integer", "required": True}},
    mutates=True, confirm="none",
    speech="Stop a running task.",
    voice_args={"target": "job_id"},
    cli=True, ui=True, voice=True)
def job_stop(ctx, job_id):
    """SIGTERM -> 1 s -> SIGKILL on the process GROUP, not the pid: the job
    runner spawns a shell that spawns the agent, and signalling only the
    leader leaves the agent running with no record that says so.

    `confirm="none"` is not a regression against the board's gated stop
    button. That gate is a UI property — the row leaves the board either way
    — and the row keeps it by arming the token itself. An op-level token
    would mean a spoken "stop task three" also needed a click, which is a
    behaviour change nobody asked for. Where a confirm class differs between
    callers, the op holds the weaker one and the UI arms explicitly
    (docs/command-protocol.md §2.9)."""
    job = load_job_exact(job_id)
    if job is None:
        return Err("no_such_job", "no job %s on record" % job_id,
                   job_id=job_id)
    # Focus moves to whatever was named, running or not. That is today's
    # order and it is deliberate: the user has just told us which task they
    # are talking about, and "it wasn't running" is an answer about that
    # task, not a reason to forget which one it was.
    set_focus(job["id"], ctx.log)
    was = job.get("status")
    name = job.get("name")
    if was != "running" or not job.get("pid"):
        return Err("not_running", "task %s is not running" % job["id"],
                   job_id=job["id"], name=name, was=was)
    try:
        os.killpg(int(job["pid"]), 15)
        time.sleep(1)
        try:
            os.killpg(int(job["pid"]), 9)
        except ProcessLookupError:
            pass
    except ProcessLookupError:
        pass                 # already gone; the record still needs updating
    except Exception as e:                                   # noqa: BLE001
        # `detail` carries the OS error so the caller can say what went
        # wrong without reading error.message, which phrase() may not.
        return Err("io_error", "could not signal task %s: %s" % (job["id"], e),
                   job_id=job["id"], name=name, detail=str(e))
    job["status"] = "stopped"
    job["updated"] = int(time.time())
    save_job(job)
    return Ok(job_id=job["id"], name=name, was=was, now="stopped")


@op("session.private",
    args={"session": {"type": "session", "required": True},
          "on": {"type": "boolean", "required": True}},
    mutates=True, confirm="token", ttl=20,
    confirm_if=lambda a: not a.get("on"),
    confirm_when="when turning privacy off",
    speech="Tell Ignis to keep his hands off a session, or to stop doing so.",
    cli=True, ui=True, voice=False)          # no spoken intent for it today
def session_private(ctx, session, on):
    """Idempotent in both directions, and gated in only one.

    Turning privacy ON only ever removes Ignis's reach, so it happens on the
    first click. Turning it OFF removes a protection the user deliberately
    placed, so it asks (docs/web-protocol.md:197-201).

    No `private_guard` here, for the obvious reason: this is the op that has
    to work ON a private session. docs/command-protocol.md §5.1 says "every
    session.* op checks it" and is over-broad — §2.13's guard row, which
    lists only the id validation, is the one that survives contact."""
    err = _registry_sh(ctx, "private", session["kind"], session["id"],
                       "on" if on else "off")
    if err is not None:
        return err
    return Ok(session=session, private=bool(on))


@op("session.dismiss",
    args={"session": {"type": "session", "required": True}},
    mutates=True, confirm="token", ttl=20,
    speech="Take a session's row off the board.",
    cli=True, ui=True, voice=False)          # no spoken intent for it today
def session_dismiss(ctx, session):
    """Gated even though it is reversible — the record moves to retired/, it
    is never deleted — because the row leaves the board either way.
    Self-healing: the session's next hook writes the record straight back.

    `no_such_session` is deliberately NOT an error. agent-registry.sh retire
    exits 0 when the record is already gone (agent-registry.sh:247) and the
    op reports retired:true, because the postcondition holds either way and
    a board that refuses to dismiss a row it is still showing is worse than
    one that dismisses a row twice.

    No `private_guard`: the board dismisses private rows today, and a mark
    means "keep your hands off what it SAID", not "keep this row forever."""
    err = _registry_sh(ctx, "retire", session["kind"], session["id"])
    if err is not None:
        return err
    return Ok(session=session, retired=True)


# Phase 1b moves the read-only six. They carry the FACTS; the `do_*` wrappers
# keep the phrasing, the LLM calls and the speaking, so every one of them
# still returns the sentence it returned before.


def _same_dir(a, b):
    """One directory as another, symlinks and trailing slashes settled.

    `/home/akhil` is a symlink to `/var/home/akhil` on this machine, and the
    two spellings are BOTH on disk in live records — the registry records
    whatever an agent's cwd printed, the projects file records what the user
    typed. Comparing the strings would put the same project in two places,
    which is the bug the browser board works around by keying projects on
    their name."""
    if not a or not b:
        return False
    return (os.path.realpath(str(a).rstrip("/"))
            == os.path.realpath(str(b).rstrip("/")))


@op("status.facts",
    args={"project_dir": {"type": "path"}},
    mutates=False, confirm="none",
    speech=("Report what tasks and sessions are doing — everything, or only "
            "one project when the user names one."),
    voice_args={"project": "project_dir"},
    cli=True, ui=True, voice=True)
def status_facts(ctx, project_dir):
    """The facts a spoken status report is composed from — never the report.

    `project_dir` NARROWS IT, and is optional (2026-08-15). "How is the
    live-animation work going?" used to have no op at all: the whole board
    was the only thing this could answer with, so the clarifier asked "which
    task or session are you referring to?" for a question that had already
    named its subject. A directory, never a name — the name is speech, and
    bind() is where speech becomes an identity (§5.3).

    The one op whose `data` is prose, and deliberately (§2.1): these strings
    ARE the prompt `do_status` feeds the model, so they cannot be structured
    without changing what Ignis says. `do_status` keeps the three-sentence
    composition, the delta against the last report, and the digit guard that
    throws a composition away when it invented a task number.

    Private sessions are OMITTED SILENTLY here rather than refused — the one
    place `private_session` is not an error. Being told about them is exactly
    the noise the mark exists to escape, and an "I have three sessions I may
    not discuss" is a leak wearing a refusal's clothes. Jobs are never
    filtered: a job carries no `kind`, so is_private() fails closed on every
    one of them (§5.1)."""
    now = time.time()
    facts = []

    def here(rec):
        """Whether one record belongs to the project asked about.

        Compared on the DIRECTORY both records already carry, not on the
        display name: two projects may share a basename, and the job's
        `project` field is whatever was spoken when it was dispatched."""
        if not project_dir:
            return True
        return _same_dir(rec.get("dir"), project_dir)

    for j in load_jobs():
        if not here(j):
            continue
        age_s = now - j.get("updated", now)
        if j.get("status") in ("running", "starting"):
            facts.append("%s (%s on %s) has been at work for %s: %s"
                         % (job_label(j), j["agent"], j.get("project", "?"),
                            fuzzy_span(now - j.get("started", now)),
                            j.get("prompt", "")[:80]))
        elif j.get("status") == "pending" and age_s < 300:
            facts.append("%s is awaiting the user's confirmation for full permissions"
                         % job_label(j))
        elif age_s < 3600:
            verb = {"done": "finished", "failed": "failed",
                    "stopped": "was stopped"}.get(j.get("status"),
                                                  j.get("status", "ended"))
            facts.append("%s (%s on %s) %s %s"
                         % (job_label(j), j["agent"], j.get("project", "?"),
                            verb, fuzzy_age(age_s)))
    # Registry sessions, aggregated: "A claude session in tts-amd is active"
    # three times over is noise a human would count, not repeat.
    active, idle = {}, {}
    marks = ignis_agents.load_private()
    for s in load_registry():
        # Hands-off sessions are absent from the SPOKEN report. They stay on
        # the browser panel, tagged, so the user's own board is still
        # complete.
        if ignis_agents.is_private(s.get("kind"), s.get("session_id"), marks):
            continue
        if not here(s):
            continue
        age_s = now - s.get("updated", 0)
        proj = os.path.basename(s.get("dir", "").rstrip("/")) or "unknown project"
        key = (s.get("kind"), proj)
        if s.get("status") == "needs_input" and age_s < 4 * 3600:
            facts.append("A %s session in %s is waiting for the user's input"
                         % (s.get("kind"), proj))
        elif s.get("status") == "running" and age_s < 8 * 3600:
            active[key] = active.get(key, 0) + 1
        elif s.get("status") == "idle" and age_s < 1800:
            idle[key] = min(idle.get(key, age_s), age_s)
    for (kind, proj), n in active.items():
        facts.append("One %s session in %s is active" % (kind, proj) if n == 1
                     else "%d %s sessions in %s are active" % (n, kind, proj))
    for (kind, proj), age_s in idle.items():
        facts.append("A %s session in %s replied %s"
                     % (kind, proj, fuzzy_age(age_s)))
    return Ok(facts=facts, count=len(facts))


@op("projects.list",
    args={},
    mutates=False, confirm="none",
    speech="List the projects Ignis knows how to dispatch work to.",
    voice_args={},
    cli=True, ui=True, voice=True)
def projects_list(ctx):
    """Every project, unfiltered — see load_projects' docstring for why the
    `skip_private=True` view is NOT this op and must not become it. The one
    caller that needs the filtered view is the clarify prompt, which is the
    thing that leaves the machine; this list is what "dispatch to X" resolves
    against, and a name missing from it is a feature that stops working."""
    projects = load_projects()
    return Ok(projects=[{"name": n, "dir": projects[n]}
                        for n in sorted(projects)],
              count=len(projects))


@op("job.diff",
    args={"job_id": {"type": "integer", "required": True}},
    mutates=False, confirm="none",
    speech="Say what a task actually changed on disk.",
    voice_args={"target": "job_id"},
    cli=True, ui=True, voice=True)
def job_diff(ctx, job_id):
    """What a task actually changed on disk — the thing job.read cannot
    answer, because that only replays the agent's own prose.

    EVERY NUMBER COMES FROM GIT. Nothing here is inferred, and the phrase
    layer that renders this stays a truthful template with no model in it:
    a report about a diff is the one place a hallucinated count would be
    indistinguishable from the truth to the person listening.

    `files` is the list in the order the sentence renders it — tracked
    changes from `diff --numstat HEAD` first, then the untracked ones, which
    never show against HEAD and are the single most common thing a
    dispatched task produces. `new` is that untracked tail on its own, so
    the caller can say "(2 brand new)" without recounting.

    SIDE EFFECT: this moves focus, unconditionally, AND PHASE 4 DECIDED IT
    STAYS THAT WAY. §2.4 proposed gating it on `ctx.caller == "voice"` once
    that value became honest, on the reasoning that a page rendering a diff
    panel has not started a conversation. It became honest in Phase 3a and
    the reasoning did not survive it: the page reaches this op by a CLICK on
    a named row, which is the user telling us which task they mean exactly as
    a voice command is. Focus is "the task the user last acted on", not a
    property of the transport — and the passive render that the objection was
    really about is `agents.snapshot`, which bypasses the op layer entirely
    and touches nothing (docs/command-protocol.md §2.2, §2.4)."""
    job = load_job_exact(job_id)
    if job is None:
        return Err("no_such_job", "no job %s on record" % job_id,
                   job_id=job_id)
    d = job.get("dir") or ""
    name = job.get("name")
    if not os.path.isdir(d):
        return Err("missing_dir", "task %s worked in a directory that is gone"
                   % job["id"], job_id=job["id"], name=name, dir=d)
    # Focus moves before the git checks, exactly as it did: the user has just
    # named a task, and "it is not a repo" is an answer ABOUT that task.
    set_focus(job["id"], ctx.log)

    def git(*a):
        try:
            r = subprocess.run(["git", "-C", d] + list(a),
                               capture_output=True, text=True, timeout=15)
            return r.stdout.strip() if r.returncode == 0 else None
        except Exception:                                    # noqa: BLE001
            return None

    if git("rev-parse", "--git-dir") is None:
        return Err("not_git", "%s is not under git" % d,
                   job_id=job["id"], name=name, dir=d)
    files, add, rem = [], 0, 0
    for line in (git("diff", "--numstat", "HEAD") or "").splitlines():
        parts = line.split("\t")
        if len(parts) == 3:
            a_, r_, f = parts
            files.append(os.path.basename(f))
            add += int(a_) if a_.isdigit() else 0
            rem += int(r_) if r_.isdigit() else 0
    # Brand-new files never show in diff-vs-HEAD, and "the agent created
    # a file" is the single most common thing a dispatched task does.
    new = [os.path.basename(f) for f in
           (git("ls-files", "--others", "--exclude-standard")
            or "").splitlines()]
    files += new
    commits = []
    since = job.get("started") or 0
    if since:
        out = git("log", "--format=%s",
                  "--since", time.strftime("%F %T", time.localtime(since))) or ""
        commits = [ln for ln in out.splitlines() if ln]
    return Ok(job_id=job["id"], name=name, dir=d, files=files, new=new,
              added=add, removed=rem, commits=commits, since=since)


@op("job.read",
    args={"job_id": {"type": "integer", "required": True}},
    mutates=False, confirm="none",
    speech="Read back what a task last reported.",
    voice_args={"target": "job_id"},
    cli=True, ui=True, voice=True)
def job_read(ctx, job_id):
    """What a task last said, as data.

    THE SPEECH DOES NOT LIVE HERE, and moving it out is the point of the op.
    `do_read` spoke from inside itself — the single clearest violation of
    §1.3 in the codebase, and the reason `handle()` still needs a bespoke
    early return for the `read` intent so the reply is not spoken twice.
    The op returns the message; the voice caller speaks it summarized, the
    page would render it, the CLI prints it.

    `nothing_to_do` rather than an empty Ok when the task has said nothing
    yet, because the caller does something quite different with it: today's
    `do_read` falls through to the session lookup, and "no message" and "a
    message that is the empty string" have to be distinguishable for that
    to keep working.

    Focus moves only when there IS something to read — matching today
    exactly, where the set_focus sits inside the branch that found a
    message. And it moves for every caller: see job.diff."""
    job = load_job_exact(job_id)
    if job is None:
        return Err("no_such_job", "no job %s on record" % job_id,
                   job_id=job_id)
    msg = job.get("last_message")
    if not msg:
        return Err("nothing_to_do", "task %s has reported nothing yet"
                   % job["id"], job_id=job["id"], name=job.get("name"))
    set_focus(job["id"], ctx.log)
    return Ok(job_id=job["id"], name=job.get("name"), message=msg,
              updated=job.get("updated") or 0)


@op("session.read",
    args={"session": {"type": "session", "required": True}},
    mutates=False, confirm="none", private_guard=True,
    speech="Read back what an agent session last said.",
    voice_args={"target": "session"},
    cli=True, ui=True, voice=True)
def session_read(ctx, session):
    """What one session last said, by its EXACT identity.

    `private_guard=True`, and this is the op the mark exists for: "keep your
    hands off" means, first of all, do not quote it back. The guard is
    applied by execute() from the registry declaration, so it cannot be
    forgotten in a body and cannot be read out of one either.

    `last_reply` first, `last_message` second, and the order matters: the
    Stop hook writes the agent's full reply to `last_reply`, while
    `last_message` is whatever a notification last clobbered it with. Reading
    them the other way round reads back a notification instead of an answer.

    The "no target → newest session that said anything" fallback is bind(),
    not this. An op given no session is bad_args; an op given a session that
    is not on record is no_such_session, never the nearest one."""
    rec = find_session(session["kind"], session["id"])
    if rec is None:
        return Err("no_such_session", "no %s session %s on record"
                   % (session["kind"], session["id"]), session=session)
    return Ok(session=session,
              project=ignis_agents.project_of(rec),
              dir=rec.get("dir") or "",
              status=rec.get("status") or "",
              message=rec.get("last_reply") or rec.get("last_message") or "",
              updated=rec.get("updated") or 0)


@op("agents.snapshot",
    args={},
    mutates=False, confirm="none",
    speech="",                               # not spoken; status.facts is
    cli=True, ui=True, voice=False)          # no spoken intent for it today
def agents_snapshot(ctx):
    """The board's view of every job and session: the §3.1 payload of
    docs/web-protocol.md, unchanged.

    A THIN WRAPPER and nothing else. It must not re-implement, re-filter or
    re-sort anything — privacy tagging, the fold rules, the display windows,
    the caps and the `invalid` count are all ignis_agents' and stay there.

    `ignis-web.py` deliberately does NOT come through here: it calls
    ignis_agents.snapshot() in-process on a four-second poll, and routing
    that through a subprocess would be a process spawn per tick for nothing.
    This is the one op where the transport bypasses the layer on purpose
    (docs/command-protocol.md §2.2), and it is safe precisely because the op
    has no guards of its own to bypass. The op exists so the CLI and the
    tests can see the same bytes the page sees."""
    return Ok(**ignis_agents.snapshot())


# Phase 1b-ii moves the seven that MUTATE something outside the job records:
# the voicemode flag, the speech path, the systemd reminder timers, and the
# two relays. The `do_*` wrappers keep every sentence they returned.


@op("voicemode.set",
    args={"on": {"type": "boolean", "required": True}},
    mutates=True, confirm="none",
    speech="Turn spoken agent replies on or off.",
    voice_args={"setting": "on"},
    cli=True, ui=True, voice=True)
def voicemode_set(ctx, on):
    """Toggle the global "the agents may speak" flag, by shelling out to the
    same `voicemode` script `do_voicemode` has always run.

    A BOOLEAN, not a free string, and that closes drift #22: today
    `do_voicemode` passes the router's `setting` straight through, and
    ROUTER_SCHEMA's enum also admits "cancel" (it is shared with the
    reminders intent), so a mis-routed voicemode/cancel runs `voicemode
    cancel`, which exits 1 and changes nothing — while Ignis says "the agents
    are muted" because the reply is chosen by `setting != "on"` and the exit
    status is never read. Here the argument cannot be anything but a boolean
    and a non-zero exit is `subprocess_failed`.

    KNOWN COLLISION, not introduced here and not fixed here. `voicemode`
    toggles ~/.config/voicemode/enabled, which is also the flag the web
    server owns as its PRESENCE flag (docs/web-protocol.md:326-345), and
    which every speech producer on the machine is gated on. `{"on": false}`
    with a page open therefore removes a flag the server believes it owns
    and silences the lot until the next connect re-creates it. That is
    today's behaviour; this op is simply the first place both meanings of
    the flag are visible at once (docs/command-protocol.md §2.15)."""
    try:
        p = subprocess.run([VOICEMODE_SH, "on" if on else "off"],
                           capture_output=True, timeout=10)
    except subprocess.TimeoutExpired:
        ctx.log("voicemode script timed out")
        return Err("timeout", "voicemode exceeded 10s")
    if p.returncode != 0:
        return Err("subprocess_failed", "voicemode exited %d" % p.returncode,
                   exit_code=p.returncode)
    return Ok(on=bool(on))


@op("speech.cancel",
    args={},
    mutates=True, confirm="none",
    speech="Stop speaking at once and discard whatever was queued.",
    voice_args={},
    cli=True, ui=True, voice=True)
def speech_cancel(ctx):
    """Barge-in: silence Ignis now and flush what he was going to say.

    `hush.sh` bumps .voice/speak-epoch — speakers queued on the speech lock
    compare their enqueue-time epoch and discard themselves — and kills the
    active utterance (`speak.py --text` and `paplay`, never the SNAC
    daemon). The new epoch is the fact this op returns; nothing else about
    the speech path crosses the boundary.

    THIS IS THE LOCAL PATH ONLY, and that is not a defect it can fix.
    `ignis-web.py`'s speech lives in its own asyncio.Queue and SNAC
    connection, cancelled in-process by `cancel_speech()` (ignis-web.py:1109)
    which bumps the epoch itself. `{"t":"cancel"}` therefore keeps calling
    that directly and MUST NOT be re-routed through here; when a voice "be
    quiet" reaches the controller as a subprocess of the server, the epoch
    bump is what the server's queued producers observe — the same
    indirection that exists today. Do not "unify" the two without re-reading
    docs/web-protocol.md §7 (docs/command-protocol.md §2.16, §7.4)."""
    try:
        subprocess.run(["bash", HUSH_SH], capture_output=True, timeout=15)
    except subprocess.TimeoutExpired:
        ctx.log("hush.sh timed out")
        return Err("timeout", "hush.sh exceeded 15s")
    try:
        with open(EPOCH_FILE) as fh:
            epoch = fh.read().strip()
    except OSError:
        epoch = "0"
    return Ok(epoch=epoch)


@op("reminder.create",
    args={"seconds": {"type": "integer", "required": True,
                      "minimum": 10, "maximum": 86400, "clamp": True},
          "text": {"type": "string"}},
    mutates=True, confirm="none",
    speech="Set a reminder to be spoken after a given delay.",
    voice_args={"when": "seconds", "text": "text"},
    cli=True, ui=True, voice=True)
def reminder_create(ctx, seconds, text=None):
    """One transient systemd timer, one line in the ledger.

    THE OP TAKES SECONDS, not a spoken phrase. `parse_when()` — "in twenty
    five minutes", "at six pm", and the None it returns rather than guess —
    is bind(), and it stays in front of execute() with the rest of the
    resolvers (docs/command-protocol.md §2.17). The 10 s–24 h clamp is
    declared on the schema instead of coded in the body, so it is one
    `clamp: True` rather than a `max(10, min(...))` nobody can find.

    `systemd-run` gets its argv straight through — no shell layer, no
    quoting seam (the _speak_raw lesson). `--collect` reaps the transient
    units so they never accumulate, and the explicit `--unit` name is what
    makes reminder.list and reminder.cancel possible at all.

    The default text is the op's because §2.17 says `text` is nullable on
    the way in and a plain string on the way out: null means a bare timer,
    and a bare timer still has to say something when it fires. It is the
    reminder's own payload, not a sentence about the reminder — the phrase
    layer's business starts with the envelope."""
    say = (text or "").strip() or "this is the reminder you asked for."
    due_ts = int(time.time() + seconds)
    unit = "ignis-reminder-%d" % int(time.time() * 1000 % 10**9)
    try:
        subprocess.run(
            ["systemd-run", "--user", "--collect", "--quiet",
             "--unit", unit,
             "--on-active=%d" % seconds,
             "--timer-property=AccuracySec=1s",
             REMIND_SH, say],
            capture_output=True, timeout=10, check=True)
    except Exception as e:                                       # noqa: BLE001
        ctx.log("reminder scheduling failed: %s" % e)
        return Err("subprocess_failed", "systemd declined the timer: %s" % e,
                   unit=unit)
    try:
        os.makedirs(os.path.dirname(REMINDERS_FILE), exist_ok=True)
        with open(REMINDERS_FILE, "a") as f:
            f.write(json.dumps({"unit": unit, "text": say,
                                "due": due_ts}) + "\n")
    except OSError:
        # The timer is armed either way; a lost ledger line costs it its
        # listing, not its ring. Never fatal, exactly as before.
        pass
    ctx.log("reminder set +%ds (%s): %r" % (seconds, unit, say[:80]))
    return Ok(unit=unit, due=due_ts, seconds=seconds, text=say)


@op("reminder.list",
    args={},
    mutates=False, confirm="none",
    speech="Say what reminders are still pending.",
    voice_args={},
    cli=True, ui=True, voice=True)
def reminder_list(ctx):
    """What is still armed, soonest first.

    A record whose timer is no longer active/activating is SKIPPED, not
    reported: the ledger is append-only, so it is a history of everything
    ever set, and systemd is the authority on what will actually ring. That
    is why this is not a no-op read of a file."""
    rows = active_reminders()
    return Ok(reminders=[{"unit": r.get("unit"), "text": r.get("text"),
                          "due": r.get("due")} for r in rows],
              count=len(rows))


@op("reminder.cancel",
    args={"units": {"type": "array", "required": True, "minItems": 1,
                    "items": {"type": "string", "minLength": 1}}},
    mutates=True, confirm="none",
    speech="Cancel reminders that are still pending.",
    voice_args={"target": "units"},
    cli=True, ui=True, voice=True)
def reminder_cancel(ctx, units):
    """Stop named transient timers. EXACT unit names, never words.

    "cancel the stretch reminder" and "cancel all" are bind(): they turn
    speech into unit names in front of execute(), the same rule job_id
    follows (§2.19). An op handed a word would have to guess which timer was
    meant, and guessing is the thing this layer exists to stop.

    A unit that is not pending is silently absent from `cancelled` rather
    than an error: `systemctl stop` on a dead unit is a no-op and the
    postcondition — that unit will not ring — holds either way. Only the
    case where NOTHING is pending is refused, because then the caller asked
    to cancel something that does not exist at all.

    Both halves go: the .timer is what is armed, the .service is what it
    would start, and stopping only the first leaves a firing in flight."""
    pending = {r.get("unit"): r for r in active_reminders()}
    if not pending:
        return Err("nothing_to_do", "no reminders pending")
    cancelled = []
    for unit in units:
        rec = pending.get(unit)
        if rec is None:
            continue
        for suffix in (".timer", ".service"):
            try:
                subprocess.run(["systemctl", "--user", "stop", unit + suffix],
                               capture_output=True, timeout=5)
            except Exception as e:                               # noqa: BLE001
                ctx.log("reminder cancel (%s%s) failed: %s"
                        % (unit, suffix, e))
        ctx.log("reminder cancelled (%s): %r"
                % (unit, (rec.get("text") or "")[:60]))
        cancelled.append({"unit": unit, "text": rec.get("text")})
    return Ok(cancelled=cancelled, count=len(cancelled))


def _send_target(ctx, job_id):
    """(job, None) or (None, Err) — the checks `do_send` makes before it
    decides whether to spawn or to arm, in the order it makes them.

    Shared by the body and by `_send_prepare`, because an ELEVATED send never
    runs the body: `execute()` arms a token instead, and a task that has just
    been retired or is still running has to be refused at arm time too. Same
    checks, same order, one copy."""
    job = load_job_exact(job_id)
    if job is None:
        return None, Err("no_such_job", "no job %s on record" % job_id,
                         job_id=job_id)
    # Focus moves to whatever was named, running or not, and BEFORE the
    # running check — the user has just told us which task they mean, and
    # "it is still at work" is an answer about that task, not a reason to
    # forget which one it was.
    set_focus(job["id"], ctx.log)
    if job.get("status") == "running":
        return None, Err("job_running", "task %s is still at work" % job["id"],
                         job_id=job["id"], name=job.get("name"))
    return job, None


def _send_prepare(ctx, job_id, instruction, elevated):
    """Arm-time half of an elevated follow-up.

    ARMING IS NOT SIDE-EFFECT FREE HERE, and that is deliberate. `do_send`
    sets the job's status to "pending" and saves the record BEFORE the
    confirmation, so an unconfirmed elevation leaves a real job-N.json on
    disk and a row on the board — the board shows what is waiting on you
    (docs/command-protocol.md §2.7, §3.1). That reservation is why it lives
    in prepare(): the body does not run on the arming pass.

    `captured` carries the elevation itself, and that is not decoration: it
    is the ONLY thing that tells the body a token was really redeemed.
    execute() passes `captured` from the redeemed record and from nowhere
    else, so `perm: "full"` cannot be reached by an `elevated: true` argument
    alone (§5.4)."""
    job, err = _send_target(ctx, job_id)
    if err is not None:
        return err
    job["updated"] = int(time.time())
    job["status"] = "pending"
    save_job(job)
    return {"captured": {"elevation": True},
            "summary": {"job_id": job["id"], "name": job.get("name"),
                        "elevated": True}}


@op("job.send",
    args={"job_id": {"type": "integer", "required": True},
          "instruction": {"type": "string", "required": True, "minLength": 1},
          "elevated": {"type": "boolean", "default": False}},
    mutates=True, confirm="token", ttl=120,
    confirm_if=lambda a: bool(a.get("elevated")),
    confirm_when="when the follow-up asks for full permissions",
    prepare=_send_prepare,
    speech="Give a finished task a follow-up instruction.",
    voice_args={"target": "job_id", "instruction": "instruction",
                "elevated": "elevated"},
    cli=True, ui=True, voice=True)
def job_send(ctx, job_id, instruction, elevated, captured=None):
    """Re-run a task with a follow-up, continuing its own session.

    `do_send`'s first half is NOT here and must not come here: the
    job-or-session preference ("session" in the target), the named-private
    refusal, the fuzzy session fallback are all bind(), and by the time the
    caller reaches this op it has already decided between `job.send` and
    `session.send` (§2.8).

    `job_running` rather than a queue: a running agent is not interruptible,
    and quietly stacking a second instruction onto one is how two prompts end
    up interleaved in one transcript. Stop it first.

    PERMISSIONS. `perm: "full"` is written here and only on the branch below,
    which `captured` is what unlocks — and execute() supplies `captured` only
    from a confirm record it has just redeemed. Phase 1b-ii left this body
    setting no `perm` at all, on the reading that §5.4 put the grant in
    `confirm.redeem`; the effect was that an elevated follow-up redeemed
    through the op layer spawned with "edits". It failed SAFE, and it was
    still broken. The grant belongs with the record it is written on, because
    `{"t":"op", ..., "confirm": <token>}` redeems by re-executing THIS op
    (§4.2) and never passes through `confirm.redeem` at all.

    An elevated call that reaches the body WITHOUT a redeemed record still
    spawns with "edits" — the branch is guarded by `captured`, not by the
    argument. Failing safe is the direction to fail in."""
    job, err = _send_target(ctx, job_id)
    if err is not None:
        return err
    job["updated"] = int(time.time())
    job["status"] = "starting"
    if captured and captured.get("elevation"):
        job["perm"] = "full"
    spawn_job(job, continue_text=instruction)
    return Ok(job_id=job["id"], name=job.get("name"), status="starting",
              continued=True, perm=job.get("perm"))


@op("session.send",
    args={"session": {"type": "session", "required": True},
          "instruction": {"type": "string", "required": True, "minLength": 1}},
    mutates=True, confirm="none", private_guard=True,
    speech="Relay an instruction into a live agent session.",
    voice_args={"target": "session", "instruction": "instruction"},
    cli=True, ui=True, voice=True)
def session_send(ctx, session, instruction):
    """Queue an instruction in a session's inbox. The global Stop hook
    delivers it — as a blocked-stop reason — when that session next finishes
    a turn; an idle session holds it until it runs again.

    `private_guard=True`, and it is the FOURTH lock on that door, not the
    first. Every caller filters marked sessions out of its candidates before
    it gets here, `agent-registry.sh` withdraws a queued file the moment the
    mark goes on, the Stop hook drops rather than delivers one it finds — and
    now execute() refuses before the body runs. All four stay: writing the
    file at all is the thing to avoid, and the cheapest guard is the one
    declared at the registration where it can be read back out (§2.12, §5.1).

    COALESCING, not replacement: a second instruction for a session that has
    not run yet is appended ("<prev>; also: <new>") rather than dropped or
    overwritten. Two things said to an agent that has not looked up yet were
    both said to it.

    The filename is `claude-<id>.json` regardless of `kind`, which is what
    the Stop hook looks for and therefore what this must keep writing — the
    inbox is a Claude Code mechanism and opencode has no equivalent hook.
    Verbatim, including the `/` → `_` squash, which is now belt-and-braces
    behind AGENT_ID_RE."""
    rec = find_session(session["kind"], session["id"])
    if rec is None:
        return Err("no_such_session", "no %s session %s on record"
                   % (session["kind"], session["id"]), session=session)
    os.makedirs(INBOX_DIR, exist_ok=True)
    path = os.path.join(INBOX_DIR,
                        "claude-%s.json" % session["id"].replace("/", "_"))
    prev = ""
    try:
        with open(path) as fh:
            prev = json.load(fh).get("text", "")
    except Exception:                                            # noqa: BLE001
        pass
    text = ("%s; also: %s" % (prev, instruction)) if prev else instruction
    # Per-process tmp name, not a fixed "<path>.tmp": two relays racing for
    # one session would otherwise open the same path with O_TRUNC, which on
    # this ntfs3 disk is the pattern that strands a sized-but-empty file
    # (§5.5). Never leave the tmp behind either.
    tmp = "%s.%d.tmp" % (path, os.getpid())
    try:
        with open(tmp, "w") as f:
            json.dump({"text": text, "ts": int(time.time()),
                       "from": "akhil"}, f)
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    ctx.log("inbox queued for %s: %r"
            % (session["id"][:12], instruction[:80]))
    return Ok(session=session, queued=True, status=rec.get("status") or "",
              coalesced=bool(prev))


# Phase 1c moves the last three, and they are the ones every safety rule in
# this file converges on: one can spawn a process with bypassPermissions, one
# deletes files out of a user's working tree, and one is the only route that
# clears a confirmation. They went last on purpose — the pattern is proven on
# seventeen ops that cannot do any of that.


def _dispatch_target(project_dir):
    """(project display name, None) or (None, Err) for a dispatch target.

    NEVER SILENTLY DEFAULT THE PROJECT. On 2026-07-20 three dispatches about
    work living in OTHER repos landed in the main one, all failed, and one
    agent invented an entire feature in the repo root rather than admit the
    mismatch (ignis-ctl.py:1381-1388). So a dispatch that names no project is
    `project_required` and the op stops there; turning that into the
    clarifying question the voice path asks — and honouring
    IGNIS_DISPATCH_DEFAULT, which is a resolution policy — is bind()'s, in
    front of execute() (§5.2).

    `project_dir` is therefore declared OPTIONAL on the schema rather than
    required: a missing one has to reach this function to be answered with
    `project_required`, and `required: True` would answer it with `bad_args`
    — the same refusal a malformed argument gets, which is exactly the
    distinction the caller needs to tell "you forgot to say where" from "that
    is not a path"."""
    if not project_dir:
        return None, Err("project_required",
                         "a dispatch must name the project it is for")
    if not os.path.isdir(project_dir):
        return None, Err("no_such_project", "%s is not a directory"
                         % project_dir, dir=project_dir)
    # Display only, and derived from the directory rather than taken as an
    # argument: the spoken name went through resolve_project(), which is
    # fuzzy, and a fuzzy string must not ride into the record a job is
    # identified by (§2.7, §5.3).
    return os.path.basename(project_dir.rstrip("/")), None


def _dispatch_prepare(ctx, agent, project_dir, instruction, elevated):
    """Arm-time half of an ELEVATED dispatch: reserve the task, write its
    record, and let the board show what is waiting on the user.

    ARMING IS NOT SIDE-EFFECT FREE HERE, deliberately. `do_dispatch` has
    always written job-N.json with status "pending" BEFORE the confirmation
    (ignis-ctl.py:1414-1417); `ignis_agents` counts `pending` as active and
    the board renders it, so an unconfirmed elevation is a real row the user
    can look at while deciding. The reservation is the point (§2.7, §3.1),
    and §3.1's "arming changes nothing" does not cover it.

    THE RESERVED ID GOES INTO `captured`, and that is what makes the redeem
    re-use this task rather than allocate a second one — an id allocated
    twice would leave the reservation on the board for ever. `captured` is
    covered by the token (§3.3) and execute() hands it to the body ONLY when
    a token was actually redeemed, which is the whole of how `perm: "full"`
    stays out of every other path."""
    name, err = _dispatch_target(project_dir)
    if err is not None:
        return err
    jid = next_job_id()
    codename = assign_name()
    now = int(time.time())
    job = {"id": jid, "agent": agent, "project": name, "dir": project_dir,
           "prompt": instruction, "status": "pending", "perm": "edits",
           "name": codename, "started": now, "updated": now}
    # Focus moves the moment the task is named, confirmed or not: the user
    # has just told us which task the conversation is about, and "it is
    # waiting on your click" is an answer about that task.
    set_focus(jid, ctx.log)
    save_job(job)
    return {"captured": {"job_id": jid, "elevation": True},
            "summary": {"job_id": jid, "name": codename, "agent": agent,
                        "project": name, "dir": project_dir}}


@op("job.dispatch",
    args={"agent": {"type": "string", "enum": ["claude", "opencode"],
                    "default": "claude"},
          "project_dir": {"type": "path"},
          "instruction": {"type": "string", "required": True, "minLength": 1},
          "elevated": {"type": "boolean", "default": False}},
    mutates=True, confirm="token", ttl=120,
    confirm_if=lambda a: bool(a.get("elevated")),
    confirm_when="when the task asks for full permissions",
    prepare=_dispatch_prepare,
    speech="Start a new coding task in a project.",
    voice_args={"agent": "agent", "project": "project_dir",
                "instruction": "instruction", "elevated": "elevated"},
    cli=True, ui=True, voice=True)
def job_dispatch(ctx, agent, project_dir, instruction, elevated,
                 captured=None):
    """Start a new task, or execute one that was armed for full permissions.

    PERMISSION POLICY (akhil, 2026-07-15; §5.4). A dispatched task runs
    `--permission-mode acceptEdits` — edits autonomous, commands denied. That
    is the default and the ONLY thing an unconfirmed path can produce.
    `perm: "full"` requires both `elevated: true` in the args AND a redeemed
    token. Never one routed utterance, and never two.

    THIS IS WHERE `perm: "full"` IS WRITTEN, and the branch it is written in
    is reachable from exactly one place: `captured` is non-empty only when
    execute() redeemed a real confirm record for this invocation (`record`,
    execute() above). Not from `elevated` alone, which any caller can assert;
    not from a caller's say-so, which is not a thing this signature can
    express. §5.4 said the write belongs in
    `confirm.redeem` and that is now corrected in the document, because
    `{"t":"op", ..., "confirm": <token>}` (§4.2) redeems by re-executing THIS
    op with the token — a redeem route that never passes through
    `confirm.redeem` at all, and which would silently downgrade to "edits" if
    the grant lived there.

    The unconfirmed elevated call fails SAFE rather than refusing: it spawns
    with "edits". That is the same direction `job.send` fails in, and the
    direction to fail in."""
    if captured:
        # The redeem pass. The task was reserved and named at arm time, so
        # nothing is allocated here — the record on disk IS the reservation
        # the user has been looking at, and the board must not gain a second
        # row for the same instruction.
        job = load_job_exact(captured.get("job_id"))
        if job is None:
            return Err("no_such_job",
                       "the reserved task is gone from the records",
                       job_id=captured.get("job_id"))
        job["perm"] = "full"
        job["status"] = "starting"
        job["updated"] = int(time.time())
        set_focus(job["id"], ctx.log)
        spawn_job(job)
        ctx.log("confirmed elevated job %d" % job["id"])
        return Ok(job_id=job["id"], name=job.get("name"),
                  agent=job.get("agent"), project=job.get("project"),
                  dir=job.get("dir"), perm="full", status="starting")
    name, err = _dispatch_target(project_dir)
    if err is not None:
        return err
    jid = next_job_id()
    codename = assign_name()
    now = int(time.time())
    job = {"id": jid, "agent": agent, "project": name, "dir": project_dir,
           "prompt": instruction, "status": "starting", "perm": "edits",
           "name": codename, "started": now, "updated": now}
    set_focus(jid, ctx.log)
    spawn_job(job)
    ctx.log("dispatch job %d (%s): %s @ %s: %s"
            % (jid, codename, agent, name, instruction))
    return Ok(job_id=jid, name=codename, agent=agent, project=name,
              dir=project_dir, perm="edits", status="starting")


def _undo_prepare(ctx, job_id):
    """Arm-time half of an undo: every guard, and the CAPTURE.

    THIS IS WHY prepare() EXISTS. The redeem deletes exactly the untracked
    paths listed here — the ones the tree held when the user was told what
    they were agreeing to. A redeem that re-scanned the tree would delete the
    file they created while deciding, which is the one mistake an undo cannot
    apologise for. So the record carries captured state, not just (op, args),
    and the token covers it (§2.11, §3.2).

    The guards run in the order `do_undo` ran them and the order is load
    bearing: focus moves after the directory and running checks but BEFORE
    the git ones, because "it is not a repo" is an answer about the task the
    user just named.

    An Err here refuses BEFORE a token is armed, so no button is ever offered
    for something that cannot happen."""
    job = load_job_exact(job_id)
    if job is None:
        return Err("no_such_job", "no job %s on record" % job_id,
                   job_id=job_id)
    d = job.get("dir") or ""
    name = job.get("name")
    if not os.path.isdir(d):
        return Err("missing_dir", "task %s worked in a directory that is gone"
                   % job["id"], job_id=job["id"], name=name, dir=d)
    if job.get("status") == "running":
        return Err("job_running", "task %s is still at work" % job["id"],
                   job_id=job["id"], name=name)
    set_focus(job["id"], ctx.log)

    def git(*a):
        try:
            r = subprocess.run(["git", "-C", d] + list(a),
                               capture_output=True, text=True, timeout=15)
            return r.stdout.strip() if r.returncode == 0 else None
        except Exception:                                        # noqa: BLE001
            return None

    if git("rev-parse", "--git-dir") is None:
        return Err("not_git", "%s is not under git" % d,
                   job_id=job["id"], name=name, dir=d)
    # COMMITTED WORK IS REFUSED OUTRIGHT. `git checkout -- .` cannot undo a
    # commit, and anything that could — reset, revert — rewrites history on a
    # tree the user may have built on since. That needs hands and eyes, not a
    # voice command with a two-minute window.
    if job.get("started"):
        commits = [ln for ln in (git("log", "--format=%h", "--since",
                                     time.strftime("%F %T",
                                                   time.localtime(
                                                       job["started"])))
                                 or "").splitlines() if ln]
        if commits:
            return Err("has_commits",
                       "task %s committed %d time(s)"
                       % (job["id"], len(commits)),
                       job_id=job["id"], name=name, commits=len(commits))
    modified = [ln.split("\t")[2] for ln in
                (git("diff", "--numstat", "HEAD") or "").splitlines()
                if len(ln.split("\t")) == 3]
    untracked = [ln for ln in (git("ls-files", "--others",
                                   "--exclude-standard") or "").splitlines()]
    total = len(modified) + len(untracked)
    if total == 0:
        return Err("nothing_to_do", "task %s has changed nothing" % job["id"],
                   job_id=job["id"], name=name)
    # Fifty files is not a spoken command's business. The cap is on the
    # BLAST RADIUS, not on the confidence of the transcript: a clean
    # "undo task three" that would discard sixty files is still the wrong
    # thing to do by voice.
    if total > 50:
        return Err("too_broad", "that would discard %d files" % total,
                   job_id=job["id"], name=name, total=total)
    return {"captured": {"modified": modified, "untracked": untracked},
            "summary": {"job_id": job["id"], "name": name,
                        "modified": modified, "untracked": untracked,
                        "total": total}}


@op("job.undo",
    args={"job_id": {"type": "integer", "required": True}},
    mutates=True, confirm="token", ttl=120,
    prepare=_undo_prepare,
    speech="Throw away the working-tree changes a task made.",
    voice_args={"target": "job_id"},
    cli=True, ui=True, voice=True)          # voice may ARM; only a click fires
def job_undo(ctx, job_id, captured=None):
    """Discard a task's working-tree changes. The redeem half — the guards
    and the capture are in `_undo_prepare`, above.

    IT DELETES EXACTLY WHAT IT CAPTURED, never a blind `git clean`. The
    untracked list comes from the confirm record, so a file the user created
    during the two minutes they spent deciding is not in it and survives.
    That is the entire reason `captured` exists.

    Every path is re-resolved against the job's OWN directory and dropped
    unless it lands inside it — `os.path.realpath` first, so neither a
    symlink nor a `..` in a name git handed us can walk out. The list is
    ours and the containment check is still not optional (§2.11).

    `git checkout -- .` restores the tracked half. It is deliberately
    scoped to the job's directory (`git -C d`) and deliberately not
    `--force`: this op is confined to one worktree and one kind of damage.

    Voice may ARM this (it is the whole point of the two-step) and may never
    fire it: `confirm="token"` with no `confirm_if`, so the body is
    unreachable without a redeemed record. Called without one, `captured` is
    None and nothing is deleted at all."""
    job = load_job_exact(job_id)
    if job is None:
        return Err("no_such_job", "no job %s on record" % job_id,
                   job_id=job_id)
    d = job.get("dir") or ""
    name = job.get("name")
    if not os.path.isdir(d):
        return Err("missing_dir", "task %s worked in a directory that is gone"
                   % job["id"], job_id=job["id"], name=name, dir=d)
    captured = captured or {}
    root = os.path.realpath(d)
    removed = 0
    try:
        subprocess.run(["git", "-C", d, "checkout", "--", "."],
                       capture_output=True, timeout=30, check=True)
        for rel in captured.get("untracked", []):
            path = os.path.realpath(os.path.join(d, rel))
            if path.startswith(root + os.sep) and os.path.isfile(path):
                os.unlink(path)
                removed += 1
    except Exception as e:                                       # noqa: BLE001
        ctx.log("undo failed for job %d: %s" % (job["id"], e))
        # The tree may be part-restored, and the caller has to be able to say
        # so — hence `detail`, which phrase() may read where error.message is
        # forbidden (§1.2).
        return Err("io_error", "undo failed for task %s: %s" % (job["id"], e),
                   job_id=job["id"], name=name, detail=str(e))
    job["status"] = "undone"
    job["updated"] = int(time.time())
    save_job(job)
    ctx.log("undo executed for job %d (%d untracked removed)"
            % (job["id"], removed))
    return Ok(job_id=job["id"], name=name,
              restored=len(captured.get("modified", [])), removed=removed,
              now="undone")


@op("confirm.redeem",
    args={"id": {"type": "string", "required": True, "minLength": 1},
          "op": {"type": "string"},
          "args": {"type": "object"}},
    mutates=True, confirm="none",
    speech="",                               # never spoken; see voice=False
    cli=True, ui=True, voice=False)
def confirm_redeem(ctx, id, op=None, args=None):
    """Clear an armed confirmation and run what it was armed for.

    `voice=False`, AND THAT FLAG IS LOAD-BEARING. The router's catalogue is
    generated from this registry with the caller's flag as the filter
    (`catalog()`), so the model is never told this op exists and cannot emit
    its name; `execute()` then refuses a voice caller a second time from the
    same declaration. That is strictly stronger than the old guarantee, which
    was that `route()` happened not to produce a verb nobody had wired into
    INTENTS.

    READ ignis-ctl.py:101-116 BEFORE TOUCHING THIS. CONFIRMISH and
    CONFIRM_CONF were a confidence floor on the confirm-shaped utterances,
    and they are deliberately gone: a threshold narrows the window in which
    an overheard "go ahead" starts a bypassPermissions job but cannot close
    it, because the attack surface is confirming by voice AT ALL. Nothing may
    reintroduce a confidence gate, an intent or alias that reaches this op,
    or an op that confirms itself inline instead of arming (§3.4).
    `do_confirm()` stays a dead end that says so out loud.

    IT DOES NOT RE-IMPLEMENT THE REDEEM — it delegates to `execute()` with
    the token, which is the same route `{"t":"op", ..., "confirm": <token>}`
    takes (§4.2). One consume, one expiry check, one place where `captured`
    reaches a body. Two redeem routes with two copies of that logic is how
    one of them silently stops granting what it should — which is exactly the
    bug this phase found in `job.send`.

    Supplying `op`/`args` binds the redemption to a specific request, which
    is how the board's row buttons keep today's (op, kind, id) compare; the
    elevation button supplies only `id`. Both remain valid, and a mismatch on
    either is refused WITHOUT CONSUMING the record — see `take()`."""
    rec = read_confirm(id)
    if rec is None:
        return Err("nothing_pending", "no confirmation armed under that id",
                   id=id)
    # Checked here as well as inside take(), because the record has to be
    # read to learn WHICH op to execute, and executing the armed op merely to
    # have `take` reject it would run the caller-flag and privacy checks of
    # an op the caller never asked for.
    if op is not None and rec.get("op") != op:
        return Err("mismatch", "that confirmation was for something else",
                   id=id, armed_for=rec.get("op"))
    if args is not None and rec.get("args") != args:
        return Err("mismatch", "that confirmation was for something else",
                   id=id, armed_for=rec.get("op"))
    # The inner call carries the caller and nothing else. It once had to
    # explicitly clear `ctx.confirmed`, because a caller holding that flag
    # would have made execute() skip the confirm rule here — leaving the
    # token unconsumed, `captured` never reaching the body, and an elevated
    # dispatch allocating a SECOND task with "edits" while the reserved one
    # sat `pending` on the board for ever. Phase 3 deleted the flag outright
    # (see `Ctx`), so there is nothing left to clear; the rule it protected
    # stands either way. Redeeming a token IS the confirmation, and nothing
    # may stand in for the record this op was handed the id of.
    inner_ctx = Ctx(caller=ctx.caller, invocation=ctx.invocation,
                    logger=ctx.log)
    inner = execute(rec["op"], rec["args"], inner_ctx, confirm=id)
    if not inner["ok"]:
        err = dict(inner["error"])
        code = err.pop("code")
        message = err.pop("message", None)
        err["op"] = inner["op"]
        return Err(code, message, **err)
    return Ok(**dict(inner["data"], op=inner["op"]))


if __name__ == "__main__":
    which = sys.argv[1] if len(sys.argv) > 1 else None
    print(json.dumps(catalog(which), indent=1, sort_keys=True))
