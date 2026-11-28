"""Learned authority: what Ignis may do on his own, earned from the user's clicks.

The brain (scripts/ignis-brain.py) acts through ignis_ops with
`caller="brain"`. A mutating op from the brain runs only if its KIND is
granted here; otherwise ignis_ops arms an approval card and the user decides
on the page. Each decision is recorded against the kind:

* approvals accumulate; GRANT_AFTER approvals with no rejection since grant
  the kind, and Ignis says so out loud;
* one rejection resets the streak and revokes a grant;
* the page's Authority panel revokes by hand.

A kind is an op plus the project it touches ("job.dispatch@tts-amd"), so
trust in one repo does not leak into another. Kinds that must never be
learned (undo, full permissions) are never asked of this module: ignis_ops
gates them with confirm tokens before authority is consulted, and
`authority_kind()` there returns None for them.

The user's own commands (voice, page, CLI) never consult this: it governs
only what the brain starts. stdlib only, like the rest of the controller.

Store: <agents>/authority.json, written tmp + os.replace under an
append-mode flock (AGENTS.md "Rules that bite")."""

import fcntl
import json
import os
import subprocess
import time

REPO = "/home/akhil/tts-amd"
VOICE = os.path.join(REPO, ".voice")
AGENTS_DIR = os.environ.get("IGNIS_AGENTS_DIR", os.path.join(VOICE, "agents"))
STORE = os.path.join(AGENTS_DIR, "authority.json")
LOCK = os.path.join(AGENTS_DIR, "locks", "authority.lock")
CONTEXT_FILE = os.path.join(AGENTS_DIR, "context.jsonl")
AGENTSPEAK = os.path.join(REPO, "agentspeak")


def _int_env(name, default):
    try:
        return max(1, int(os.environ.get(name, default)))
    except ValueError:
        return default


GRANT_AFTER = _int_env("IGNIS_AUTHORITY_AFTER", 3)
HISTORY_MAX = 8           # decisions kept per kind, newest last


def _empty():
    return {"version": 1, "kinds": {}}


def load():
    try:
        with open(STORE) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return _empty()
    if not isinstance(data, dict) or not isinstance(data.get("kinds"), dict):
        return _empty()
    return data


def _save(data):
    os.makedirs(AGENTS_DIR, exist_ok=True)
    tmp = "%s.%d.tmp" % (STORE, os.getpid())
    with open(tmp, "w") as fh:
        json.dump(data, fh, indent=1, sort_keys=True)
    os.replace(tmp, STORE)


class _Locked(object):
    def __enter__(self):
        os.makedirs(os.path.dirname(LOCK), exist_ok=True)
        self.fh = open(LOCK, "a")
        fcntl.flock(self.fh, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        try:
            fcntl.flock(self.fh, fcntl.LOCK_UN)
        finally:
            self.fh.close()


def granted(kind):
    """True only for a kind the user has let Ignis take on. Fail closed: an
    unreadable store grants nothing."""
    if not kind:
        return False
    rec = load()["kinds"].get(kind)
    return bool(rec and rec.get("granted"))


def _entry(data, kind, label):
    rec = data["kinds"].setdefault(kind, {
        "label": label or kind, "granted": False, "streak": 0,
        "approved": 0, "rejected": 0, "history": []})
    if label:
        rec["label"] = label
    return rec


def record(kind, approved, label=None, now=None):
    """One decision on a brain request of this kind.

    Returns {"kind", "label", "granted", "streak", "granted_now",
    "revoked_now", "needed"}."""
    now = int(now or time.time())
    with _Locked():
        data = load()
        rec = _entry(data, kind, label)
        was = bool(rec.get("granted"))
        if approved:
            rec["approved"] = rec.get("approved", 0) + 1
            rec["streak"] = rec.get("streak", 0) + 1
            if not was and rec["streak"] >= GRANT_AFTER:
                rec["granted"] = True
                rec["granted_at"] = now
        else:
            rec["rejected"] = rec.get("rejected", 0) + 1
            rec["streak"] = 0
            if was:
                rec["granted"] = False
                rec["revoked_at"] = now
        hist = rec.setdefault("history", [])
        hist.append({"ts": now, "approved": bool(approved)})
        del hist[:-HISTORY_MAX]
        rec["updated"] = now
        _save(data)
    out = {"kind": kind, "label": rec["label"],
           "granted": bool(rec["granted"]), "streak": rec["streak"],
           "granted_now": bool(rec["granted"]) and not was,
           "revoked_now": was and not rec["granted"],
           "needed": max(0, GRANT_AFTER - rec["streak"])}
    if out["granted_now"]:
        _context("Ignis earned the authority to %s without asking "
                 "(%d approvals in a row)." % (rec["label"], rec["streak"]))
    elif out["revoked_now"]:
        _context("The user declined Ignis's request; he must ask again "
                 "before he will %s." % rec["label"])
    return out


def revoke(kind, now=None):
    """Take a grant back by hand (the page's Authority panel). True if
    something changed. The streak resets too, so it must be re-earned."""
    now = int(now or time.time())
    with _Locked():
        data = load()
        rec = data["kinds"].get(kind)
        if rec is None or not (rec.get("granted") or rec.get("streak")):
            return False
        was = bool(rec.get("granted"))
        rec["granted"] = False
        rec["streak"] = 0
        rec["revoked_at"] = now
        rec["updated"] = now
        _save(data)
    if was:
        _context("The user withdrew Ignis's authority to %s." % rec["label"])
    return True


def listing():
    """Every kind with any history, granted first, then most recent."""
    out = []
    for kind, rec in load()["kinds"].items():
        out.append({"kind": kind, "label": rec.get("label") or kind,
                    "granted": bool(rec.get("granted")),
                    "streak": int(rec.get("streak") or 0),
                    "needed": max(0, GRANT_AFTER - int(rec.get("streak") or 0)),
                    "approved": int(rec.get("approved") or 0),
                    "rejected": int(rec.get("rejected") or 0),
                    "granted_at": rec.get("granted_at"),
                    "updated": rec.get("updated") or 0})
    out.sort(key=lambda r: (not r["granted"], -(r["updated"] or 0)))
    return out


def _context(event):
    """A line in today's working memory, so chat and the brain know."""
    try:
        with open(CONTEXT_FILE, "a") as fh:
            fh.write(json.dumps({"ts": int(time.time()), "event": event}) + "\n")
    except OSError:
        pass


def announce(text):
    """Say it now, in Ignis's voice, and show it on the page (source "ignis
    brain", see ignis-web's /speak). Detached; silent under IGNIS_NO_SPEAK
    (the validation sandboxes)."""
    if os.environ.get("IGNIS_NO_SPEAK") == "1" or not text:
        return
    try:
        subprocess.Popen(["setsid", "-f", AGENTSPEAK, "--force", "--raw",
                          "--source", "ignis brain", "--", text],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
    except OSError:
        pass
