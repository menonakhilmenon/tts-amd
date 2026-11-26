#!/usr/bin/env python3
"""One home for reading the agent registry and the job manager's state.

`ignis-ctl.py` turns these records into *spoken* prose (`gather_status_facts`);
the browser front-end wants the same facts as *data*, refreshed every few
seconds. Both read the same two directories, so the readers live here and
neither side owns them — the same rule `ignis_noise.py` documents for the
noise heuristic: import it, never copy it.

    load_registry() / load_jobs()   raw records, exactly what the callers
                                    used to do inline (no filtering)
    snapshot()                      the display view: what is alive right
                                    now, ranked, capped, JSON-ready

`snapshot()` deliberately returns epoch timestamps rather than rendered ages.
Ages tick every second; timestamps do not, so the server can hash a snapshot
and skip the broadcast when nothing has actually changed, and the page can
re-render "12m ago" on its own clock without asking for anything.

Standalone check (prints the snapshot the page would get):

    .venv/bin/python scripts/ignis_agents.py
"""
import contextlib
import fcntl
import json
import os
import re
import sys
import time

REPO = "/home/akhil/tts-amd"
VOICE = os.path.join(REPO, ".voice")
# Same two definitions as ignis-ctl.py:50-52, deliberately: IGNIS_AGENTS_DIR
# redirects the mutable job state for sandboxed validation runs, while the
# registry is machine-wide and written by hooks that know only the real path.
AGENTS_DIR = os.environ.get("IGNIS_AGENTS_DIR", os.path.join(VOICE, "agents"))
# IGNIS_REGISTRY_ROOT moves the machine-wide half too — the registry, the
# privacy marks, the locks. It is the same variable agent-registry.sh reads,
# and it exists so the validation suite can exercise locking and pruning
# against a scratch directory rather than the live registry. A hook must
# never set it; the default is the only value that is ever right in anger.
REG_ROOT = os.environ.get("IGNIS_REGISTRY_ROOT", os.path.join(VOICE, "agents"))
REG_DIR = os.path.join(REG_ROOT, "registry")
# Privacy marks are machine-wide for the same reason the registry is: they are
# written by hooks that know only the real path.
PRIVATE_DIR = os.path.join(REG_ROOT, "private")
LOCK_DIR = os.path.join(REG_ROOT, "locks")
JOBS_DIR = os.path.join(AGENTS_DIR, "jobs")
FOCUS_FILE = os.path.join(AGENTS_DIR, "focus.json")
# Where agent-registry.sh explains itself. Read by nothing here; named so the
# panel's "unreadable" count has somewhere to point.
ERR_LOG = os.path.join(REG_ROOT, "registry.log")

JOB_RE = re.compile(r"job-\d+\.json")

# Display windows. The spoken report (gather_status_facts) uses tighter ones
# because a status report is three sentences and everything in it is read
# aloud; a panel you glance at can afford a longer tail, and hiding a session
# that answered 40 minutes ago is worse than showing it greyed out.
JOB_DONE_WINDOW = 3600          # ended jobs stay listed for an hour
SESSION_WINDOWS = {             # by status: how old a record may be
    "needs_input": 4 * 3600,
    "running": 8 * 3600,
    "idle": 2 * 3600,
}
# Ranking: what a human scans for first. needs_input is a *person* blocked on
# them, so it outranks anything merely working.
JOB_ORDER = {"pending": 0, "running": 1, "starting": 1,
             "failed": 3, "stopped": 4, "done": 4}
SESSION_ORDER = {"needs_input": 0, "running": 1, "idle": 2}

JOB_MAX = 12
SESSION_MAX = 12
# How many of a folded group's sessions the panel can expand to. Past this
# the group is a number again, which is the honest thing for it to be.
MEMBERS_MAX = 8
# Enough to tell two tasks apart at a glance; the full text is one voice
# command away ("what did Locke say"), and every extra kilobyte here is
# broadcast to every open tab on every change.
PROMPT_CHARS = 160
MESSAGE_CHARS = 240


# ------------------------------------------------------------------ readers

def _valid_record(rec):
    """A record we can act on: an object that names its own session.

    A record missing `kind` or `session_id` cannot be matched against a
    privacy mark, addressed, or grouped — it is debris wearing a JSON hat.
    Checked BEFORE is_private, which now fails closed and would otherwise
    flag every nameless record as private and give each one its own row on
    the panel: noisiest exactly when things are already broken."""
    return isinstance(rec, dict) and rec.get("kind") and rec.get("session_id")


def load_registry(reg_dir=None, bad=None):
    """Every session record the hooks and the OpenCode plugin have written.

    `bad` is an optional list that collects the paths of records that would
    not parse. Unreadable records are still skipped rather than raised — one
    corrupt file must never blank the panel — but since 2026-08-07 they are
    COUNTED rather than silently dropped: two all-NUL .tmp files sat in the
    registry for weeks, their sessions simply absent, with no signal
    anywhere that anything had been lost."""
    out = []
    reg_dir = reg_dir or REG_DIR
    if os.path.isdir(reg_dir):
        for f in os.listdir(reg_dir):
            if f.endswith(".json"):
                path = os.path.join(reg_dir, f)
                rec = _read_json(path, bad)
                if rec is None:
                    continue
                if not _valid_record(rec):
                    if bad is not None:
                        bad.append(path)
                    continue
                out.append(rec)
    return out


def load_jobs(jobs_dir=None):
    """Dispatched jobs, newest activity first."""
    out = []
    jobs_dir = jobs_dir or JOBS_DIR
    if os.path.isdir(jobs_dir):
        for f in os.listdir(jobs_dir):
            if JOB_RE.fullmatch(f):
                try:
                    with open(os.path.join(jobs_dir, f)) as fh:
                        out.append(json.load(fh))
                except Exception:
                    pass
    out.sort(key=lambda j: j.get("updated", j.get("started", 0)), reverse=True)
    return out


def load_private(priv_dir=None):
    """The set of sessions the user has told Ignis to keep his hands off.

    One empty file per session, named <kind>-<session id> — the same
    convention the registry and the inbox use. Read as a whole set because
    every caller wants to ask about a dozen sessions at once, and a missing
    directory simply means nothing is private."""
    try:
        return set(os.listdir(priv_dir or PRIVATE_DIR))
    except OSError:
        return set()


def is_private(kind, session_id, marks=None):
    """Whether one session carries the hands-off mark. `marks` is the result
    of load_private(), passed in when checking many sessions in a row.

    Fails CLOSED. A session we cannot NAME cannot be matched against a mark,
    so we cannot show that the user did not mark it — and everything gated on
    this answer is an act ON the session: quote its text, read it aloud, put
    its project name in a prompt to a cloud model, relay an instruction into
    it. Every one of those is the wrong thing to do to a session that cannot
    be identified. Before 2026-08-07 this returned False for a missing
    session_id, and built the key as "-<sid>" for a missing kind so that a
    kind-less record matched no mark and was silently public: two ways to
    answer "not private" to a question we had no business answering at all.
    """
    if not kind or not session_id:
        return True
    if marks is None:
        marks = load_private()
    return "%s-%s" % (kind, str(session_id).replace("/", "_")) in marks


def load_focus(path=None):
    """The task vague references resolve to ('tell him to…'). Same 45 min
    horizon as ignis-ctl's get_focus, so the page marks the same task the
    controller would act on."""
    try:
        with open(path or FOCUS_FILE) as fh:
            f = json.load(fh)
    except Exception:
        return None
    if time.time() - f.get("ts", 0) > 2700:
        return None
    return f.get("job_id")


# ------------------------------------------------------------------ helpers

def project_of(rec):
    d = (rec.get("dir") or "").rstrip("/")
    return os.path.basename(d) or "?"


def _clip(s, n):
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[:n - 1] + "…"


def pid_alive(pid):
    """Best-effort liveness for a job's runner.

    A job whose record says "running" but whose process is gone died without
    ignis-job.sh getting to write the ending — the panel should say so rather
    than show a task that has been "working" since Tuesday. PIDs are recycled,
    so this can only ever be a hint; it is never used to change the record."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    if pid <= 0:
        return None
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True                      # exists, just not ours to signal
    except Exception:
        return None


def _fresh_files(dirpath, cutoff, suffix=".json"):
    """Paths whose mtime is at least `cutoff`.

    A pre-filter, not the filter: the record's own `updated` field decides
    what is shown. mtime can only ever be NEWER than `updated` (a sweep
    rewrites the file but preserves the timestamp), so nothing displayable is
    dropped here — it just saves parsing a hundred dead sessions every tick."""
    out = []
    try:
        with os.scandir(dirpath) as it:
            for e in it:
                if not e.name.endswith(suffix) or not e.is_file():
                    continue
                try:
                    if e.stat().st_mtime >= cutoff:
                        out.append(e.path)
                except OSError:
                    pass
    except OSError:
        pass
    return out


def _read_json(path, bad=None):
    """Parse one record, or None. `bad` collects what would not parse.

    Readers take NO lock, deliberately: every write in agent-registry.sh is
    tmp+rename and rename is atomic, so a reader sees the old file whole or
    the new one whole. There is nothing to synchronise with."""
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        if bad is not None:
            bad.append(path)
        return None
    except Exception:
        if bad is not None:
            bad.append(path)
        return None


@contextlib.contextmanager
def record_lock(kind, session_id, timeout=2.0):
    """The registry write lock for one record, as agent-registry.sh takes it.

    NOTHING IN THIS MODULE USES IT, and that is not an oversight — readers
    need no lock (see _read_json). It is here so the protocol is written down
    in both languages, and so the validation suite can hold the lock from
    Python and prove the bash side blocks against it.

    If you ever write a Python writer, the contract is: this exact sidecar
    path, opened in APPEND mode — never "w", which is an O_TRUNC, and on this
    ntfs3 disk a truncate racing another truncate is what wedged five daemons
    in D-state on 2026-07-18 — one record at a time, never two locks held at
    once, and always a timeout. On timeout, decide deliberately whether to
    proceed unlocked (what `upsert` does, because a stalled hook stalls a
    Claude Code session) or to give up (what maintenance does)."""
    os.makedirs(LOCK_DIR, exist_ok=True)
    path = os.path.join(LOCK_DIR, "%s-%s.lock"
                        % (kind, str(session_id).replace("/", "_")))
    fh = open(path, "a")
    deadline = time.time() + timeout
    got = False
    try:
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                got = True
                break
            except OSError:
                if time.time() >= deadline:
                    break
                time.sleep(0.05)
        yield got
    finally:
        if got:
            with contextlib.suppress(OSError):
                fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()


# ----------------------------------------------------------------- snapshot

def snapshot(now=None):
    """The agent overview, JSON-ready.

    {"ts", "jobs": [...], "sessions": [...], "counts": {...},
     "hidden": {"jobs": n, "sessions": n}, "invalid": n}
    """
    now = now or time.time()
    focus = load_focus()
    # Per-call, not module-global: this runs every few seconds for the life
    # of the server, and a global accumulator would only ever grow.
    bad = []

    jobs = []
    for path in _fresh_files(JOBS_DIR, now - JOB_DONE_WINDOW - 86400):
        if not JOB_RE.fullmatch(os.path.basename(path)):
            continue
        j = _read_json(path, bad)
        if j is not None:
            jobs.append(j)

    # THE ONE EDGE THIS BOARD ALWAYS HAD AND NEVER SAID. A dispatched task IS
    # a session: `ignis-job.sh` records the id its agent came up with, and
    # that same agent registers itself through the Claude hooks / the OpenCode
    # plugin, so it lands in the registry too. Until 2026-08-14 the snapshot
    # carried both halves and named neither, and one agent showed up as two
    # unrelated rows — a task working in tts-amd, and, further down, a claude
    # session idling in tts-amd. Same process. The link is (agent kind,
    # session id) because that is exactly how the registry names a record.
    #
    # Built from every job parsed above, not from the capped `shown_jobs`
    # below: a session whose task has aged off the board is still that task's
    # session, and saying so is strictly better than the row it used to get.
    job_sessions = {}
    for j in jobs:
        sid = j.get("session_id")
        if sid:
            job_sessions[(j.get("agent") or "?", str(sid))] = {
                "id": j.get("id"),
                "name": j.get("name") or None,
                "status": j.get("status") or "?",
            }

    shown_jobs, hidden_jobs = [], 0
    for j in jobs:
        status = j.get("status") or "?"
        updated = j.get("updated") or j.get("started") or 0
        active = status in ("running", "starting", "pending")
        if not active and now - updated > JOB_DONE_WINDOW:
            hidden_jobs += 1
            continue
        live = pid_alive(j.get("pid")) if active else None
        shown_jobs.append({
            "id": j.get("id"),
            "name": j.get("name") or None,
            "agent": j.get("agent") or "?",
            "project": j.get("project") or project_of(j),
            "dir": j.get("dir") or "",
            "status": status,
            "live": live,
            "perm": j.get("perm") or None,
            # The other end of the edge above, so the page can draw it from
            # either side without indexing the whole board twice. Empty until
            # the agent has reported an id (a task in `starting` has none yet).
            "session_id": str(j.get("session_id") or ""),
            "prompt": _clip(j.get("prompt"), PROMPT_CHARS),
            "last_message": _clip(j.get("last_message"), MESSAGE_CHARS),
            "started": j.get("started") or 0,
            "updated": updated,
            "focus": j.get("id") == focus,
        })
    shown_jobs.sort(key=lambda j: (JOB_ORDER.get(j["status"], 2),
                                   -(j["updated"] or 0)))
    if len(shown_jobs) > JOB_MAX:
        hidden_jobs += len(shown_jobs) - JOB_MAX
        shown_jobs = shown_jobs[:JOB_MAX]

    oldest = now - max(SESSION_WINDOWS.values())
    marks = load_private()
    sessions, groups, hidden_sessions = [], {}, 0
    for path in _fresh_files(REG_DIR, oldest):
        s = _read_json(path, bad)
        if s is None:
            continue
        if not _valid_record(s):
            bad.append(path)
            continue
        status = s.get("status") or "?"
        updated = s.get("updated") or 0
        window = SESSION_WINDOWS.get(status)
        if window is None or now - updated > window:
            # "ended", or alive-but-ancient. Not an error, just not news.
            hidden_sessions += 1
            continue
        private = is_private(s.get("kind"), s.get("session_id"), marks)
        # The task this session IS, if it is one (see job_sessions above).
        owner = job_sessions.get((s.get("kind") or "?",
                                  str(s.get("session_id") or "")))
        row = {
            "id": s.get("session_id") or "",
            "kind": s.get("kind") or "?",
            "project": project_of(s),
            "dir": s.get("dir") or "",
            "status": status,
            "updated": updated,
            "count": 1,
            "private": private,
            # {"id", "name", "status"} of the task this session runs as, or
            # null for a session the user started himself. The distinction is
            # the spine of the hierarchy the page draws: Ignis dispatched the
            # first kind and did not dispatch the second.
            "job": owner,
            # The Stop hook stores the reply under `last_reply`; SessionStart
            # and the OpenCode plugin write `last_message`. Either is the
            # last thing this session said. A private session should have no
            # stored text at all — the hooks stop recording it the moment the
            # mark appears — but a record written BEFORE it was marked still
            # carries what it said then, and that must not surface now.
            "last_message": "" if private else _clip(
                s.get("last_reply") or s.get("last_message"), MESSAGE_CHARS),
        }
        # Same rule the spoken report uses: four identical "a claude session
        # in tts-amd is idle" rows are a number, not four facts. A session
        # WAITING on the user is never merged — each one is a separate person
        # blocked, and each needs its own line. A private one is never merged
        # either: folding it into a public group would put a session Ignis
        # must not touch behind a row that invites you to address it.
        # A session that IS a task is never merged either: it has a name, a
        # prompt and a row of its own one level up, and folding it into "3
        # claude sessions in tts-amd" would hide the one edge on this board
        # that explains why any of them are there.
        key = (row["kind"], row["project"], status)
        if status == "needs_input" or private or owner:
            sessions.append(row)
        elif key in groups:
            g = groups[key]
            g["count"] += 1
            # Who is actually in the group. A folded row used to be a dead
            # end: it said "×4" and there was no way, from the panel or
            # anywhere else, to reach the other three — so a row action on
            # one of them was impossible to express. Ids and timestamps only
            # (no text), capped, so an eight-session project costs a few
            # hundred bytes on a broadcast that only fires when something
            # actually changed.
            if len(g["members"]) < MEMBERS_MAX:
                g["members"].append({"id": row["id"], "updated": updated})
            if updated > g["updated"]:        # the group wears its newest face
                g.update({"id": row["id"], "updated": updated,
                          "last_message": row["last_message"],
                          "dir": row["dir"]})
        else:
            row["members"] = [{"id": row["id"], "updated": updated}]
            groups[key] = row
            sessions.append(row)
    sessions.sort(key=lambda s: (SESSION_ORDER.get(s["status"], 3),
                                 -(s["updated"] or 0)))
    if len(sessions) > SESSION_MAX:
        hidden_sessions += sum(s["count"] for s in sessions[SESSION_MAX:])
        sessions = sessions[:SESSION_MAX]

    counts = {
        "jobs_active": sum(1 for j in shown_jobs
                           if j["status"] in ("running", "starting")),
        "jobs_pending": sum(1 for j in shown_jobs if j["status"] == "pending"),
        # Sessions count SESSIONS, not rows — a row may stand for several.
        "needs_input": sum(s["count"] for s in sessions
                           if s["status"] == "needs_input"),
        "sessions_running": sum(s["count"] for s in sessions
                                if s["status"] == "running"),
        "sessions_idle": sum(s["count"] for s in sessions
                             if s["status"] == "idle"),
    }
    return {"ts": int(now), "jobs": shown_jobs, "sessions": sessions,
            "counts": counts,
            "hidden": {"jobs": hidden_jobs, "sessions": hidden_sessions},
            # Files that would not parse this tick. A NUMBER, never the
            # contents and never a row each: the panel is glanceable, and a
            # permanently broken record must not permanently shout. It is
            # inside the watcher's digest (ignis-web.py hashes everything but
            # `ts`), so corruption appearing or clearing broadcasts for free,
            # and `agent-registry.sh prune` quarantines the file — so the
            # count returns to zero on its own. Loud enough to notice,
            # transient by construction.
            "invalid": len(bad)}


if __name__ == "__main__":
    json.dump(snapshot(), sys.stdout, indent=1)
    print()
