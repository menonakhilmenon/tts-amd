#!/usr/bin/env python3
"""One home for reading the agent registry and the job manager's state.

`ignis-ctl.py` speaks these records; the browser front-end shows them as
data. Both import the readers from here — import, never copy.

    load_registry() / load_jobs()   raw records, unfiltered
    snapshot()                      the display view: what is alive now,
                                    ranked, capped, JSON-ready

`snapshot()` returns epoch timestamps, not rendered ages, so a snapshot only
changes when the facts do: the server can hash it to skip no-op broadcasts,
and the page renders "12m ago" on its own clock.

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
# Same definitions as ignis-ctl.py. IGNIS_AGENTS_DIR redirects job state for
# sandboxed validation runs; the registry stays machine-wide (hooks know only
# the real path).
AGENTS_DIR = os.environ.get("IGNIS_AGENTS_DIR", os.path.join(VOICE, "agents"))
# IGNIS_REGISTRY_ROOT (also read by agent-registry.sh) moves the registry,
# privacy marks and locks to a scratch dir for the validation suite. Hooks
# must never set it.
REG_ROOT = os.environ.get("IGNIS_REGISTRY_ROOT", os.path.join(VOICE, "agents"))
REG_DIR = os.path.join(REG_ROOT, "registry")
# Machine-wide, like the registry: written by hooks.
PRIVATE_DIR = os.path.join(REG_ROOT, "private")
LOCK_DIR = os.path.join(REG_ROOT, "locks")
JOBS_DIR = os.path.join(AGENTS_DIR, "jobs")
FOCUS_FILE = os.path.join(AGENTS_DIR, "focus.json")
# agent-registry.sh's log. Unused here; named for the panel's "unreadable" count.
ERR_LOG = os.path.join(REG_ROOT, "registry.log")

JOB_RE = re.compile(r"job-\d+\.json")

# Display windows. Longer than the spoken report's: a glanceable panel can
# afford a tail that would be too much read aloud.
JOB_DONE_WINDOW = 3600          # ended jobs stay listed for an hour
SESSION_WINDOWS = {             # by status: how old a record may be
    "needs_input": 4 * 3600,
    "running": 8 * 3600,
    "idle": 2 * 3600,
}
# Ranking: needs_input (a person blocked) outranks anything merely working.
JOB_ORDER = {"pending": 0, "running": 1, "starting": 1,
             "failed": 3, "stopped": 4, "done": 4}
SESSION_ORDER = {"needs_input": 0, "running": 1, "idle": 2}

JOB_MAX = 12
SESSION_MAX = 12
# How many of a folded group's sessions the panel can expand to.
MEMBERS_MAX = 8
# Enough to tell tasks apart; every byte is broadcast to every tab on change.
PROMPT_CHARS = 160
MESSAGE_CHARS = 240


# ------------------------------------------------------------------ readers

def _valid_record(rec):
    """A record we can act on: an object that names its own session.

    Without `kind` and `session_id` it cannot be matched, addressed or
    grouped. Check this BEFORE is_private, which fails closed and would give
    every nameless record its own private row."""
    return isinstance(rec, dict) and rec.get("kind") and rec.get("session_id")


def load_registry(reg_dir=None, bad=None):
    """Every session record the hooks and the OpenCode plugin have written.

    Unreadable or invalid records are skipped (one corrupt file must never
    blank the panel) and their paths appended to `bad`, if given, so the loss
    is counted rather than silent."""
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

    One empty file per session, named <kind>-<session id> (the registry and
    inbox convention). A missing directory means nothing is private."""
    try:
        return set(os.listdir(priv_dir or PRIVATE_DIR))
    except OSError:
        return set()


def is_private(kind, session_id, marks=None):
    """Whether one session carries the hands-off mark. `marks` is the result
    of load_private(), passed in when checking many sessions in a row.

    Fails CLOSED: a session missing its kind or id cannot be matched against
    a mark, and every caller is about to act ON the session (quote it, speak
    it, send it to a cloud prompt, relay into it), so it counts as private.
    """
    if not kind or not session_id:
        return True
    if marks is None:
        marks = load_private()
    return "%s-%s" % (kind, str(session_id).replace("/", "_")) in marks


def load_focus(path=None):
    """The task vague references resolve to ('tell him to…'). Same 45 min
    horizon as ignis-ctl's get_focus."""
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

    Flags a "running" job whose runner died without recording its end. PIDs
    are recycled, so this is a display hint only, never written back."""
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

    A cheap pre-filter; the record's `updated` field decides what is shown.
    mtime is never older than `updated`, so nothing displayable is dropped."""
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

    Readers take no lock: every agent-registry.sh write is tmp + rename,
    which is atomic, so a reader sees the old file or the new one whole."""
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

    Unused by this module (readers need no lock); it documents the protocol
    in Python and lets the validation suite prove the bash side blocks on it.

    Writer contract: this exact sidecar path, opened in APPEND mode (never
    "w": concurrent O_TRUNC opens can wedge in D-state), one lock at a time,
    always a timeout. On timeout either proceed unlocked (`upsert`, since a
    stalled hook stalls a session) or give up (maintenance)."""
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

BRAIN_STATE = os.path.join(AGENTS_DIR, "brain", "state.json")
BRAIN_QUEUE = os.path.join(AGENTS_DIR, "brain", "queue")
BRAIN_STALE = 1200      # a "thinking" older than this is a crashed worker


def brain_summary(now=None):
    """What Ignis's planning mind is doing, for the page (ignis-brain.py
    writes the state). `thinking` is believed only while fresh."""
    now = now or time.time()
    st = _read_json(BRAIN_STATE) or {}
    thinking = (st.get("status") == "thinking"
                and now - (st.get("since") or 0) < BRAIN_STALE)
    try:
        queued = sum(1 for n in os.listdir(BRAIN_QUEUE) if n.endswith(".json"))
    except OSError:
        queued = 0
    return {"status": "thinking" if thinking else "idle",
            "current": st.get("current") if thinking else None,
            "since": st.get("since") if thinking else None,
            "queued": queued,
            "last_request": st.get("last_request"),
            "last_reply": _clip(st.get("last_reply"), MESSAGE_CHARS),
            "last_at": st.get("last_at"),
            "last_error": st.get("last_error")}


def _authority():
    try:
        import ignis_authority
        return ignis_authority.listing()
    except Exception:                                        # noqa: BLE001
        return []


def snapshot(now=None):
    """The agent overview, JSON-ready.

    {"ts", "jobs": [...], "sessions": [...], "counts": {...},
     "hidden": {"jobs": n, "sessions": n}, "invalid": n}
    """
    now = now or time.time()
    focus = load_focus()
    # Per-call: a module-global accumulator would grow for the server's life.
    bad = []

    jobs = []
    for path in _fresh_files(JOBS_DIR, now - JOB_DONE_WINDOW - 86400):
        if not JOB_RE.fullmatch(os.path.basename(path)):
            continue
        j = _read_json(path, bad)
        if j is not None:
            jobs.append(j)

    # A dispatched task IS a registry session too. Link them by (agent kind,
    # session id), the registry's own key, so one agent is not two unrelated
    # rows. Built from every parsed job, not the capped `shown_jobs`: a
    # session whose task aged off the board is still that task's session.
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
            # The other end of the job<->session edge. Empty until the agent
            # reports an id (a `starting` task has none yet).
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
            # null for a session the user started himself.
            "job": owner,
            # Stop hook writes `last_reply`; SessionStart and the OpenCode
            # plugin write `last_message`. Blanked for a private session: a
            # record written before the mark may still carry old text.
            "last_message": "" if private else _clip(
                s.get("last_reply") or s.get("last_message"), MESSAGE_CHARS),
        }
        # Fold identical (kind, project, status) sessions into one counted
        # row, as the spoken report does. Never folded: needs_input (each is
        # a separate blocked person), private (must not hide behind an
        # addressable row), and a task's own session (it has its own row).
        key = (row["kind"], row["project"], status)
        if status == "needs_input" or private or owner:
            sessions.append(row)
        elif key in groups:
            g = groups[key]
            g["count"] += 1
            # Members make each folded session addressable. Ids and
            # timestamps only, capped, to keep broadcasts small.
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
            "brain": brain_summary(now),
            "authority": _authority(),
            "hidden": {"jobs": hidden_jobs, "sessions": hidden_sessions},
            # Count of files that would not parse this tick (a number, not
            # rows). Part of the broadcast digest, so changes are pushed;
            # `agent-registry.sh prune` quarantines them, so it self-clears.
            "invalid": len(bad)}


if __name__ == "__main__":
    json.dump(snapshot(), sys.stdout, indent=1)
    print()
