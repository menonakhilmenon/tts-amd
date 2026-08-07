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
import json
import os
import re
import sys
import time

REPO = "/var/mnt/hdd/tts-amd"
VOICE = os.path.join(REPO, ".voice")
# Same two definitions as ignis-ctl.py:50-52, deliberately: IGNIS_AGENTS_DIR
# redirects the mutable job state for sandboxed validation runs, while the
# registry is machine-wide and written by hooks that know only the real path.
AGENTS_DIR = os.environ.get("IGNIS_AGENTS_DIR", os.path.join(VOICE, "agents"))
REG_DIR = os.path.join(VOICE, "agents", "registry")
# Privacy marks are machine-wide for the same reason the registry is: they are
# written by hooks that know only the real path.
PRIVATE_DIR = os.path.join(VOICE, "agents", "private")
JOBS_DIR = os.path.join(AGENTS_DIR, "jobs")
FOCUS_FILE = os.path.join(AGENTS_DIR, "focus.json")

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
# Enough to tell two tasks apart at a glance; the full text is one voice
# command away ("what did Locke say"), and every extra kilobyte here is
# broadcast to every open tab on every change.
PROMPT_CHARS = 160
MESSAGE_CHARS = 240


# ------------------------------------------------------------------ readers

def load_registry(reg_dir=None):
    """Every session record the hooks and the OpenCode plugin have written."""
    out = []
    reg_dir = reg_dir or REG_DIR
    if os.path.isdir(reg_dir):
        for f in os.listdir(reg_dir):
            if f.endswith(".json"):
                try:
                    with open(os.path.join(reg_dir, f)) as fh:
                        out.append(json.load(fh))
                except Exception:
                    pass                 # half-written or hand-edited record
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
    of load_private(), passed in when checking many sessions in a row."""
    if not session_id:
        return False
    if marks is None:
        marks = load_private()
    return "%s-%s" % (kind or "", str(session_id).replace("/", "_")) in marks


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


def _read_json(path):
    try:
        with open(path) as fh:
            return json.load(fh)
    except Exception:
        return None


# ----------------------------------------------------------------- snapshot

def snapshot(now=None):
    """The agent overview, JSON-ready.

    {"ts", "jobs": [...], "sessions": [...], "counts": {...},
     "hidden": {"jobs": n, "sessions": n}}
    """
    now = now or time.time()
    focus = load_focus()

    jobs = []
    for path in _fresh_files(JOBS_DIR, now - JOB_DONE_WINDOW - 86400):
        if not JOB_RE.fullmatch(os.path.basename(path)):
            continue
        j = _read_json(path)
        if j is not None:
            jobs.append(j)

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
        s = _read_json(path)
        if s is None:
            continue
        status = s.get("status") or "?"
        updated = s.get("updated") or 0
        window = SESSION_WINDOWS.get(status)
        if window is None or now - updated > window:
            # "ended", or alive-but-ancient. Not an error, just not news.
            hidden_sessions += 1
            continue
        private = is_private(s.get("kind"), s.get("session_id"), marks)
        row = {
            "id": s.get("session_id") or "",
            "kind": s.get("kind") or "?",
            "project": project_of(s),
            "dir": s.get("dir") or "",
            "status": status,
            "updated": updated,
            "count": 1,
            "private": private,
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
        key = (row["kind"], row["project"], status)
        if status == "needs_input" or private:
            sessions.append(row)
        elif key in groups:
            g = groups[key]
            g["count"] += 1
            if updated > g["updated"]:        # the group wears its newest face
                g.update({"id": row["id"], "updated": updated,
                          "last_message": row["last_message"],
                          "dir": row["dir"]})
        else:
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
            "hidden": {"jobs": hidden_jobs, "sessions": hidden_sessions}}


if __name__ == "__main__":
    json.dump(snapshot(), sys.stdout, indent=1)
    print()
