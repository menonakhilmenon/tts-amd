#!/usr/bin/env python3
"""Ignis's planning mind: a headless Claude, consulted for anything that needs
thought, acting on the machine only through Ignis's ops.

Qwen stays the interface (clarify/route/chat, scripts/ignis-ctl.py). When the
router picks `brain.ask`, or a task the brain is following finishes, a request
is queued here and ONE worker drains the queue:

    ignis-brain.py ask [--source S] -- TEXT   queue a request from the user
    ignis-brain.py wake --job N               a watched task ended: review it
    ignis-brain.py worker                     drain the queue (spawned by both)
    ignis-brain.py run -- TEXT                one request in the foreground,
                                              reply on stdout, nothing spoken
    ignis-brain.py status | reset             state | forget the session

Each request runs `claude -p` resumed on the brain's own session, with no
built-in tools (`--tools ""`), no hooks and no MCP server but
scripts/ignis-mcp.py, whose tools are ops executed with caller "brain". What a
brain op may change is decided in code by learned authority (ignis_ops
`_authority_gate`, scripts/ignis_authority.py), not by this prompt.

The final reply is spoken in Ignis's voice (agentspeak --force --raw) and
shown on the page; "(nothing to report)" is not spoken. Every reply and
request goes into today's working memory, so Qwen's chat knows what the brain
did.

stdlib only, host python3, like the rest of the controller. State:
<agents>/brain/ (queue/, state.json, notes.jsonl, brain.log)."""

import argparse
import fcntl
import glob
import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ignis_ops  # noqa: E402

REPO = ignis_ops.REPO
BRAIN_DIR = ignis_ops.BRAIN_DIR
QUEUE_DIR = os.path.join(BRAIN_DIR, "queue")
STATE = ignis_ops.BRAIN_STATE
NOTES = ignis_ops.BRAIN_NOTES
LOCK = os.path.join(BRAIN_DIR, "worker.lock")
LOG = os.path.join(BRAIN_DIR, "brain.log")
MCP_CONFIG = os.path.join(BRAIN_DIR, "mcp.json")
CONTEXT_FILE = os.path.join(ignis_ops.AGENTS_DIR, "context.jsonl")
AGENTSPEAK = os.path.join(REPO, "agentspeak")
MCP_PY = os.path.join(REPO, "scripts", "ignis-mcp.py")

CMD = os.environ.get("IGNIS_BRAIN_CMD", "claude")
MODEL = os.environ.get("IGNIS_BRAIN_MODEL", "")
TIMEOUT = int(os.environ.get("IGNIS_BRAIN_TIMEOUT", "900"))
# Outside the repo, so no CLAUDE.md/AGENTS.md is discovered upward: the brain
# is an orchestrator, not a contributor to tts-amd.
CWD = os.path.expanduser(os.environ.get("IGNIS_BRAIN_CWD",
                                        "~/.local/state/ignis-brain"))
# A fresh session after this many turns or hours, so context stays small.
SESSION_TURNS = int(os.environ.get("IGNIS_BRAIN_SESSION_TURNS", "30"))
SESSION_HOURS = float(os.environ.get("IGNIS_BRAIN_SESSION_HOURS", "12"))
QUIET = "(nothing to report)"

SYSTEM = """You are the planning mind of Ignis Scientia, the user's voice \
assistant on their Linux workstation. A small local model (Qwen) talks with the \
user; it hands you whatever needs real thought. You drive the coding agents \
on this machine (Claude Code and OpenCode tasks) on the user's behalf.

How you act:
- Your ONLY tools are Ignis's operations (the ignis tools). You have no shell \
and no file access; agents do the hands-on work. To get code read, changed or \
tested, dispatch a task (job_dispatch) or follow one up (job_send) with a \
clear, self-contained brief: what to do, where, how to know it is done, and \
"do not commit" unless the user asked for commits.
- Look before you act: agents_snapshot shows every task and session, \
projects_list maps project names to directories, job_read/job_diff show what \
a task said and changed.
- A task runs with edits allowed and commands denied. Never ask for elevated \
permissions unless the user explicitly asked for them.
- AUTHORITY: anything that changes something runs at once only if the user \
has come to trust you with that kind of action; otherwise it comes back \
needs_approval and the user is asked on their page with your `reason`. That \
is normal and expected — do not retry, do not route around it. Write every \
`reason` as one plain sentence the user can approve at a glance.
- Never touch a private session. Never invent task numbers or ids: take them \
from the tools.
- Be economical: do what was asked, then stop. When a task you started \
finishes you will be woken to review it; follow up only when the work is \
clearly incomplete or wrong.

Your final message is SPOKEN ALOUD by Ignis to the user, so write it as \
Ignis: a composed, courteous British valet ("sir" sparingly), one to three \
short sentences, plain speech — no markdown, lists, code, paths or ids \
beyond a task's codename and number. Say what you did or found and what \
waits on the user (e.g. a card to approve). If you were woken and there is \
nothing worth saying, reply exactly: (nothing to report)"""


def log(msg):
    os.makedirs(BRAIN_DIR, exist_ok=True)
    with open(LOG, "a") as fh:
        fh.write("[%s] %s\n" % (time.strftime("%F %T"), msg))


def _atomic_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.%d.tmp" % (path, os.getpid())
    with open(tmp, "w") as fh:
        json.dump(obj, fh, indent=1)
    os.replace(tmp, path)


def load_state():
    return ignis_ops.brain_state()


def save_state(**kw):
    st = load_state()
    st.update(kw)
    st["updated"] = int(time.time())
    _atomic_json(STATE, st)
    return st


def context_event(text):
    try:
        with open(CONTEXT_FILE, "a") as fh:
            fh.write(json.dumps({"ts": int(time.time()), "event": text}) + "\n")
    except OSError:
        pass


# ------------------------------------------------------------------ the queue

def enqueue(item):
    os.makedirs(QUEUE_DIR, exist_ok=True)
    item = dict(item, ts=time.time())
    name = "%017.6f-%d.json" % (item["ts"], os.getpid())
    _atomic_json(os.path.join(QUEUE_DIR, name), item)
    log("queued %s" % json.dumps(item)[:200])
    return name


def queued():
    return sorted(glob.glob(os.path.join(QUEUE_DIR, "*.json")))


def spawn_worker():
    """Detached, so the asking process (the controller) can exit at once."""
    with open(LOG, "a") as logf:
        subprocess.Popen([sys.executable, os.path.abspath(__file__), "worker"],
                         start_new_session=True, stdout=logf, stderr=logf,
                         stdin=subprocess.DEVNULL)


def worker():
    """Drain the queue under an exclusive lock. A second worker exits at once
    (the holder will reach its item); the re-check after unlocking closes the
    race with an item queued between the last listing and the unlock."""
    os.makedirs(BRAIN_DIR, exist_ok=True)
    while True:
        with open(LOCK, "a") as lk:
            try:
                fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return 0
            try:
                while True:
                    items = queued()
                    if not items:
                        break
                    path = items[0]
                    try:
                        with open(path) as fh:
                            item = json.load(fh)
                    except (OSError, ValueError):
                        item = None
                    try:
                        os.unlink(path)
                    except OSError:
                        pass
                    if item:
                        try:
                            process(item)
                        except Exception as e:              # noqa: BLE001
                            log("process failed: %r" % e)
                            save_state(status="idle", current=None)
            finally:
                fcntl.flock(lk, fcntl.LOCK_UN)
        if not queued():
            return 0


# ------------------------------------------------------------- one request

def take_notes():
    """Notes (decisions on the brain's cards) since the last run."""
    st = load_state()
    off = int(st.get("notes_offset") or 0)
    try:
        size = os.path.getsize(NOTES)
    except OSError:
        return []
    if size < off:
        off = 0
    out = []
    with open(NOTES) as fh:
        fh.seek(off)
        for line in fh:
            try:
                out.append(json.loads(line)["text"])
            except (ValueError, KeyError, TypeError):
                continue
        save_state(notes_offset=fh.tell())
    return out[-12:]


def memory_text():
    """Ignis's long-term and today's working memory, as chat sees it."""
    try:
        import ignis_memory
        return ignis_memory.memory_block(working_cap=20)
    except Exception as e:                                   # noqa: BLE001
        log("memory unavailable: %r" % e)
        return ""


def build_prompt(item, fresh):
    now = time.strftime("%A %d %B %Y, %H:%M")
    parts = ["It is %s." % now]
    if fresh:
        mem = memory_text()
        if mem:
            parts.append(mem)
    notes = take_notes()
    if notes:
        parts.append("Since your last turn:\n" + "\n".join("- " + n
                                                          for n in notes))
    if item.get("kind") == "wake":
        job = ignis_ops.load_job_exact(item.get("job_id")) or {}
        if not job:
            return None
        rounds = int(job.get("rounds") or 0)
        parts.append(
            "Task %s (%s), a %s task in %s that you are following, has %s.\n"
            "Its brief: %s\n%s\n"
            "Review it against what the user wanted (job_diff / job_read for "
            "detail). Follow up with job_send only if the work is clearly "
            "incomplete or wrong (%d of %d follow-ups used); otherwise report "
            "the outcome."
            % (job.get("id"), job.get("name") or "unnamed",
               job.get("agent"), job.get("project"),
               "FAILED" if job.get("status") == "failed" else "finished",
               ignis_ops._clip_text(job.get("prompt"), 600),
               ("Its error: %s" % job.get("error")) if job.get("error")
               else "Its final message: %s"
               % ignis_ops._clip_text(job.get("last_message"), 1500),
               rounds, ignis_ops.BRAIN_ROUNDS))
    else:
        parts.append("The user (via %s) says: \"%s\""
                     % ("voice" if item.get("source") == "voice"
                        else "the page" if item.get("source") == "ui"
                        else "the command line", item.get("text", "")))
    return "\n\n".join(parts)


def mcp_config():
    cfg = {"mcpServers": {"ignis": {
        "type": "stdio", "command": sys.executable, "args": [MCP_PY],
        # The sandboxes redirect state; the server must see the same files.
        "env": {k: v for k, v in os.environ.items()
                if k.startswith("IGNIS_")}}}}
    _atomic_json(MCP_CONFIG, cfg)
    return MCP_CONFIG


def run_claude(prompt, session_id):
    """(reply, session_id) or raises RuntimeError."""
    os.makedirs(CWD, exist_ok=True)
    args = [CMD, "-p", "--output-format", "json",
            "--tools", "",
            "--strict-mcp-config", "--mcp-config", mcp_config(),
            "--allowedTools", "mcp__ignis",
            "--permission-prompts", "none",
            # No hooks: the brain's turns must not register on the board or
            # be narrated by the Stop hook; Ignis speaks the reply itself.
            "--settings", json.dumps({"disableAllHooks": True}),
            "--system-prompt", SYSTEM]
    if MODEL:
        args += ["--model", MODEL]
    if session_id:
        args += ["--resume", session_id]
    args += ["--", prompt]
    env = dict(os.environ, IGNIS_PRIVATE="1")
    t0 = time.time()
    p = subprocess.run(args, cwd=CWD, env=env, capture_output=True,
                       text=True, timeout=TIMEOUT, stdin=subprocess.DEVNULL)
    log("claude exit %d in %.1fs" % (p.returncode, time.time() - t0))
    if p.stderr.strip():
        log("stderr: %s" % p.stderr.strip()[-600:])
    try:
        out = json.loads(p.stdout)
    except ValueError:
        raise RuntimeError("unparseable output (exit %d): %r"
                           % (p.returncode, p.stdout[-300:]))
    if p.returncode != 0 or out.get("is_error"):
        raise RuntimeError("claude failed: %r" % str(out.get("result"))[:300])
    return (str(out.get("result") or "").strip(),
            out.get("session_id") or session_id)


def speak(text):
    if os.environ.get("IGNIS_NO_SPEAK") == "1" or not text:
        return
    subprocess.Popen(["setsid", "-f", AGENTSPEAK, "--force", "--raw",
                      "--source", "ignis brain", "--", text],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL)


def think(item, speak_reply=True):
    """One request through Claude. Returns the reply (may be QUIET)."""
    st = load_state()
    sid = st.get("session_id")
    age_h = (time.time() - (st.get("session_started") or 0)) / 3600.0
    if sid and (int(st.get("turns") or 0) >= SESSION_TURNS
                or age_h >= SESSION_HOURS):
        log("session %s retired (%s turns, %.1f h)"
            % (sid, st.get("turns"), age_h))
        sid = None
    prompt = build_prompt(item, fresh=not sid)
    if prompt is None:
        log("nothing to think about: %r" % item)
        return QUIET
    label = (item.get("text") or "task %s ended" % item.get("job_id"))
    save_state(status="thinking", current=ignis_ops._clip_text(label, 160),
               since=int(time.time()))
    try:
        try:
            reply, new_sid = run_claude(prompt, sid)
        except RuntimeError as e:
            if not sid:
                raise
            # A resumed session can be gone (pruned, other machine): one
            # fresh attempt, with memory, before giving up.
            log("resume failed (%s); starting fresh" % e)
            sid = None
            reply, new_sid = run_claude(build_prompt(item, fresh=True), None)
    except (RuntimeError, subprocess.TimeoutExpired, OSError) as e:
        log("brain failed: %r" % e)
        save_state(status="idle", current=None, last_error=str(e)[:300])
        msg = ("I'm afraid my deliberations came to nothing just now; the "
               "planning side did not answer.")
        if speak_reply and item.get("kind") != "wake":
            speak(msg)
        context_event("Ignis's planning mind failed on: %s" % label[:160])
        return msg
    if new_sid != st.get("session_id"):
        save_state(session_id=new_sid, session_started=int(time.time()),
                   turns=0)
    st = save_state(status="idle", current=None, last_error=None,
                    turns=int(load_state().get("turns") or 0) + 1,
                    last_reply=ignis_ops._clip_text(reply, 600),
                    last_request=ignis_ops._clip_text(label, 160),
                    last_at=int(time.time()))
    quiet = reply.strip().lower().strip(".") == QUIET.strip("().").lower() \
        or reply.strip() == QUIET
    context_event("Ignis's planning mind, on \"%s\": %s"
                  % (ignis_ops._clip_text(label, 120),
                     "nothing to report" if quiet
                     else ignis_ops._clip_text(reply, 400)))
    if speak_reply and not quiet:
        speak(reply)
    log("reply: %r" % reply[:300])
    return QUIET if quiet else reply


def process(item):
    think(item, speak_reply=True)


# ---------------------------------------------------------------------- CLI

def main(argv):
    ap = argparse.ArgumentParser(prog="ignis-brain.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("ask")
    a.add_argument("--source", default="cli")
    a.add_argument("text", nargs="+")
    w = sub.add_parser("wake")
    w.add_argument("--job", type=int, required=True)
    sub.add_parser("worker")
    r = sub.add_parser("run")
    r.add_argument("text", nargs="+")
    sub.add_parser("status")
    sub.add_parser("reset")
    ns = ap.parse_args(argv)

    if ns.cmd == "ask":
        enqueue({"kind": "ask", "text": " ".join(ns.text),
                 "source": ns.source})
        spawn_worker()
    elif ns.cmd == "wake":
        enqueue({"kind": "wake", "job_id": ns.job})
        spawn_worker()
    elif ns.cmd == "worker":
        return worker()
    elif ns.cmd == "run":
        print(think({"kind": "ask", "text": " ".join(ns.text),
                     "source": "cli"}, speak_reply=False))
    elif ns.cmd == "status":
        st = load_state()
        st["queued"] = len(queued())
        print(json.dumps(st, indent=1))
    elif ns.cmd == "reset":
        save_state(session_id=None, turns=0, session_started=None)
        print("the brain starts its next request with a fresh session")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
