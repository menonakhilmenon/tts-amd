#!/usr/bin/env python3
"""Ignis memory — working, long-term, and archival tiers, consolidated nightly.

Tiers (all under $IGNIS_AGENTS_DIR/memory/, sandbox-safe like the rest of
the controller state):

  working    the day's raw happenings: context.jsonl records (user<->Ignis
             exchanges plus task events) since the last dream. Injected into
             Ignis's prompts together with long-term memory.
  long-term  long-term.json: durable knowledge, size-capped (MAX_LT_CHARS),
             injected into every prompt. Entries age: recent ones older than
             AGE_DAYS are condensed together, and when the store is over
             budget (or condensed entries go stale) the least relevant are
             evicted INTO the archive — memory fades, it is never destroyed.
  archival   archive/: one dream report per day (YYYY-MM-DD.md), a searchable
             facts ledger (facts.jsonl), and the rotated raw context logs
             (raw/context-YYYY-MM-DD.jsonl). Queried on demand via recall.

The DREAM (nightly systemd timer, or `ignis --dream`): summarize the day's
working memory with cloud GLM, write durable items to long-term memory and
key details to the archive, then age/evict long-term and rotate the day's
raw context. On cloud failure the resident Qwen3-30B consolidates instead
(temperature 0.2, provenance noted in the archive report); only if BOTH
fail does the dream abort and the raw context wait for the next night.
The local 3B model is deliberately never used here — it invents specifics
(see ignis-ctl.py); Qwen is the same model trusted for status reports.

CLI:
  ignis_memory.py dream           run the nightly consolidation now
  ignis_memory.py render          print the memory block as injected
  ignis_memory.py recall "<q>"    search archival facts + day summaries
  ignis_memory.py compact         aging/eviction only, no LLM (deterministic)
  ignis_memory.py status          tier sizes and last-dream time (JSON)
"""
import json
import math
import os
import re
import subprocess
import sys
import time

REPO = "/home/akhil/tts-amd"
AGENTS_DIR = os.environ.get("IGNIS_AGENTS_DIR",
                            os.path.join(REPO, ".voice", "agents"))
MEM_DIR = os.path.join(AGENTS_DIR, "memory")
LT_FILE = os.path.join(MEM_DIR, "long-term.json")
STATE_FILE = os.path.join(MEM_DIR, "state.json")
ARCHIVE_DIR = os.path.join(MEM_DIR, "archive")
FACTS_FILE = os.path.join(ARCHIVE_DIR, "facts.jsonl")
RAW_DIR = os.path.join(ARCHIVE_DIR, "raw")
CONTEXT_FILE = os.path.join(AGENTS_DIR, "context.jsonl")
LOG = os.path.join(REPO, ".voice", "ignis.log")

# Dreaming is offline and latency-insensitive; use the big cloud model.
# Timeout/retries are env-tunable mainly so validation can exercise the
# local-fallback path without sitting through 2x300s (a bad model name
# HANGS the full timeout in opencode rather than erroring fast).
DREAM_MODEL = os.environ.get("IGNIS_DREAM_MODEL", "zai-coding-plan/glm-5.1")
DREAM_TIMEOUT = int(os.environ.get("IGNIS_DREAM_TIMEOUT", "300"))
DREAM_RETRIES = int(os.environ.get("IGNIS_DREAM_RETRIES", "1"))

MAX_LT_CHARS = 3500   # long-term budget — injected into every prompt
AGE_DAYS = 14         # recent entries older than this get condensed
STALE_DAYS = 45       # condensed entries older than this may be evicted
WORKING_CAP = 30      # max working-memory records injected
KEEP_SECONDS = 7200   # rotation keeps this much recent context for continuity


def log(msg):
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        with open(LOG, "a") as f:
            f.write("[%s] memory: %s\n" % (time.strftime("%F %T"), msg))
    except OSError:
        pass


def day_of(ts):
    return time.strftime("%Y-%m-%d", time.localtime(ts))


# ------------------------------------------------------------------ LLM (cloud)

def llm_cloud(prompt, timeout=300, retries=1):
    # Nightly job — patience over snappiness: glm-5.1's reasoning time is
    # high-variance (usually ~20s, occasionally minutes). On timeout, kill
    # the WHOLE process group: killing just the bash wrapper orphans the
    # opencode client, which keeps the request burning a provider slot and
    # holds the stdout pipe (Python then blocks past its own timeout) —
    # today's cascade of "server stalls" was exactly these orphans piling
    # up. Cool down before retrying so the provider slot clears.
    script = 'source "%s/scripts/llm.sh"; llm_run "$1"' % REPO
    env = dict(os.environ, LLM_MODEL=DREAM_MODEL)
    for attempt in range(retries + 1):
        p = subprocess.Popen(["bash", "-c", script, "_", prompt],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, env=env, start_new_session=True)
        try:
            out, _ = p.communicate(timeout=timeout)
            if out.strip():
                return out.strip()
            log("llm_cloud attempt %d returned empty" % (attempt + 1))
        except subprocess.TimeoutExpired:
            try:
                os.killpg(p.pid, 9)
            except ProcessLookupError:
                pass
            p.communicate()
            log("llm_cloud attempt %d timed out (%ss), tree killed"
                % (attempt + 1, timeout))
            if attempt >= retries:
                raise
        time.sleep(30)
    return ""


def llm_local(prompt, timeout=240):
    """Fallback consolidator: the resident Qwen3-30B at temperature 0.2.
    Used only when the cloud dream fails — trusted since the smart-model
    upgrade (2026-07-17; same model composes status reports), and a
    skipped dream has costs too: working memory keeps accumulating until
    a night finally succeeds."""
    script = 'source "%s/scripts/llm.sh"; llm_run_local "$1" 0.2 %d' \
        % (REPO, timeout - 10)
    p = subprocess.Popen(["bash", "-c", script, "_", prompt],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         text=True, start_new_session=True)
    try:
        out, _ = p.communicate(timeout=timeout)
        return out.strip()
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, 9)
        except ProcessLookupError:
            pass
        p.communicate()
        log("llm_local timed out (%ss), tree killed" % timeout)
        return ""


def extract_json(text):
    m = re.search(r"\{.*\}", text, re.S)
    return json.loads(m.group(0)) if m else None


# ------------------------------------------------------------------- long-term

def load_long_term():
    try:
        data = json.load(open(LT_FILE))
        return [e for e in data.get("entries", []) if e.get("text")]
    except Exception:
        return []


def save_long_term(entries):
    os.makedirs(MEM_DIR, exist_ok=True)
    with open(LT_FILE + ".tmp", "w") as f:
        json.dump({"entries": entries}, f, indent=1)
    os.replace(LT_FILE + ".tmp", LT_FILE)


def lt_chars(entries):
    return sum(len(e.get("text", "")) for e in entries)


def add_long_term(entries, items, now=None):
    """Append dream items as recent-tier entries; returns the added entries."""
    now = now or int(time.time())
    nid = max([e.get("id", 0) for e in entries] or [0]) + 1
    added = []
    for it in items:
        text = str(it.get("text", "")).strip()[:300]
        if not text:
            continue
        # Skip near-duplicates of what we already know.
        if any(text.lower() == e["text"].lower() for e in entries):
            continue
        imp = it.get("importance", 3)
        imp = max(1, min(5, int(imp) if str(imp).lstrip("-").isdigit() else 3))
        e = {"id": nid, "created": now, "updated": now,
             "text": text, "importance": imp, "tier": "recent"}
        entries.append(e)
        added.append(e)
        nid += 1
    return added


def render_for_dream(entries):
    """Long-term entries with ids — the dream may revise them by id."""
    return "\n".join(
        "- [id %d, importance %d, %s] %s"
        % (e.get("id", 0), e.get("importance", 3),
           day_of(e.get("created", 0)), e["text"])
        for e in sorted(entries, key=lambda e: e.get("created", 0)))


def render_long_term(entries=None):
    entries = load_long_term() if entries is None else entries
    lines = []
    for e in sorted(entries, key=lambda e: e.get("created", 0)):
        stamp = time.strftime("%b %d", time.localtime(e.get("created", 0)))
        lines.append("- [%s] %s" % (stamp, e["text"]))
    return "\n".join(lines)


# --------------------------------------------------------------------- working

def get_state():
    try:
        return json.load(open(STATE_FILE))
    except Exception:
        return {}


def save_state(state):
    os.makedirs(MEM_DIR, exist_ok=True)
    with open(STATE_FILE + ".tmp", "w") as f:
        json.dump(state, f)
    os.replace(STATE_FILE + ".tmp", STATE_FILE)


def working_records(cap=None):
    """context.jsonl records since the last dream (fallback: last 36h),
    chronological. This IS the working memory — the controller already logs
    every exchange and task event there. The freshest KEEP_SECONDS stay in
    even right after a dream, matching what rotation keeps for continuity."""
    now = time.time()
    since = min(get_state().get("last_dream_ts") or (now - 36 * 3600),
                now - KEEP_SECONDS)
    out = []
    try:
        for line in open(CONTEXT_FILE):
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if rec.get("ts", 0) > since:
                out.append(rec)
    except OSError:
        pass
    return out[-cap:] if cap else out


def render_record(rec, width=170):
    stamp = time.strftime("%H:%M", time.localtime(rec.get("ts", 0)))
    if "event" in rec:
        return "%s note: %s" % (stamp, rec["event"][:width])
    return "%s user: %s | ignis: %s" % (stamp, rec.get("user", "")[:width],
                                        rec.get("ignis", "")[:width])


def render_working(cap=WORKING_CAP):
    return "\n".join(render_record(r) for r in working_records(cap))


def last_activity_ts():
    """Timestamp of the most recent context record, or None."""
    last = None
    try:
        for line in open(CONTEXT_FILE):
            try:
                last = json.loads(line).get("ts") or last
            except ValueError:
                pass
    except OSError:
        pass
    return last


def memory_block(working_cap=WORKING_CAP):
    """The block injected into Ignis's prompts: long-term + today's working."""
    parts = []
    lt = render_long_term()
    if lt:
        parts.append("Ignis's long-term memory (durable background "
                     "knowledge, oldest first):\n" + lt)
    w = render_working(working_cap)
    if w:
        parts.append("Ignis's working memory — today so far (oldest "
                     "first):\n" + w)
    return "\n\n".join(parts)


# -------------------------------------------------------------------- archival

def append_facts(facts, day=None):
    day = day or day_of(time.time())
    os.makedirs(ARCHIVE_DIR, exist_ok=True)
    now = int(time.time())
    with open(FACTS_FILE, "a") as f:
        for fact in facts:
            text = str(fact.get("text", "")).strip()[:400]
            if not text:
                continue
            f.write(json.dumps({"ts": now, "day": day,
                                "topic": str(fact.get("topic", ""))[:60],
                                "text": text}) + "\n")


STOPWORDS = {"the", "a", "an", "is", "was", "are", "were", "what", "did",
             "do", "does", "you", "i", "we", "it", "that", "this", "of",
             "to", "in", "on", "and", "or", "my", "your", "about", "me",
             "remember", "recall", "happened", "with", "for", "when", "how"}


EMB_FILE = os.path.join(MEM_DIR, "facts-emb.jsonl")
EMB_MODEL = os.environ.get("IGNIS_EMBED_MODEL", "qwen3-embedding:0.6b")
# Per model: (document format, query format, cosine cutoff). Measured on the
# live archive (14 paraphrased questions + 10 unanswerable near-misses):
# qwen3-embedding at 0.52 kept 14/14 answers and leaked 0/10; nomic had no
# cutoff that did both (at its 0.5 it leaked all 10 into the chat prompt).
# nomic also needs its task prefixes, or every pair lands near 0.45.
_EMB_STYLES = {
    "qwen3-embedding": ("{topic}: {text}",
                        "Instruct: Given a question, retrieve the memory "
                        "records that answer it\nQuery: {q}", 0.52),
    "nomic-embed-text": ("search_document: {topic}: {text}",
                         "search_query: {q}", 0.5),
}
EMB_DOC, EMB_QUERY, EMB_CUTOFF = next(
    (v for k, v in _EMB_STYLES.items() if EMB_MODEL.startswith(k)),
    _EMB_STYLES["qwen3-embedding"])
# Bump EMB_VER whenever the embedding text format changes so stale cache
# lines are ignored and re-embedded. Cache lines also carry the model.
EMB_VER = 3
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:8000")


def _embed(texts):
    """Embed texts via local ollama. Raises on any failure."""
    import urllib.request
    req = urllib.request.Request(
        OLLAMA_URL + "/api/embed",
        # num_ctx: facts are a few hundred characters; the model's default
        # 32k window reserves ~0.6 GB of VRAM beside the voice model for
        # nothing (1.2 GB -> 0.6 GB resident).
        data=json.dumps({"model": EMB_MODEL, "input": texts,
                         "options": {"num_ctx": 1024}}).encode(),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())["embeddings"]


def _fact_key(rec):
    return "%s|%s" % (rec.get("topic", ""), rec.get("text", ""))


def _cos(a, b):
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(x * x for x in b)) or 1.0
    return dot / (na * nb)


def _recall_semantic(query, facts, n):
    """Embedding recall: cosine over locally-embedded facts (cached in
    facts-emb.jsonl, embedded lazily), plus a small keyword bonus so
    exact codenames still pin the top slot."""
    cache = {}
    try:
        for line in open(EMB_FILE):
            try:
                rec = json.loads(line)
                if rec.get("ver") == EMB_VER and rec.get("m") == EMB_MODEL:
                    cache[rec["k"]] = rec["v"]
            except (ValueError, KeyError):
                continue
    except OSError:
        pass
    missing = [f for f in facts if _fact_key(f) not in cache]
    if missing:
        vecs = _embed([EMB_DOC.format(topic=f.get("topic", ""),
                                      text=f.get("text", ""))
                       for f in missing])
        with open(EMB_FILE, "a") as out:
            for f, v in zip(missing, vecs):
                cache[_fact_key(f)] = v
                out.write(json.dumps({"k": _fact_key(f), "v": v,
                                      "ver": EMB_VER, "m": EMB_MODEL})
                          + "\n")
    qv = _embed([EMB_QUERY.format(q=query)])[0]
    words = {w for w in re.sub(r"[^a-z0-9 ]", " ", query.lower()).split()
             if w not in STOPWORDS and len(w) > 2}
    scored = []
    for f in facts:
        s = _cos(qv, cache[_fact_key(f)])
        hay = ("%s %s" % (f.get("topic", ""), f.get("text", ""))).lower()
        s += 0.05 * sum(1 for w in words if w in hay)
        scored.append((s, f.get("ts", 0), f))
    scored.sort(key=lambda t: (t[0], t[1]), reverse=True)
    # The keyword bonus still lifts exact codename matches over the cutoff.
    return [t for t in scored[:n] if t[0] >= EMB_CUTOFF]


def recall(query, n=5):
    """Search the archival facts ledger: semantic (local embeddings, with
    keyword fallback when ollama is unavailable). Returns rendered lines."""
    facts = []
    try:
        for line in open(FACTS_FILE):
            try:
                facts.append(json.loads(line))
            except ValueError:
                continue
    except OSError:
        return ""
    if not facts:
        return ""
    try:
        top = _recall_semantic(query, facts, n)
    except Exception:
        words = {w for w in re.sub(r"[^a-z0-9 ]", " ", query.lower()).split()
                 if w not in STOPWORDS and len(w) > 2}
        if not words:
            return ""
        top = []
        for rec in facts:
            hay_topic = rec.get("topic", "").lower()
            hay_text = rec.get("text", "").lower()
            score = sum(2 for w in words if w in hay_topic) \
                + sum(1 for w in words if w in hay_text)
            if score > 0:
                top.append((score, rec.get("ts", 0), rec))
        top.sort(key=lambda t: (t[0], t[1]), reverse=True)
        top = top[:n]
    return "\n".join("- [%s] %s: %s" % (r.get("day", "?"), r.get("topic", "?"),
                                        r.get("text", ""))
                     for _, _, r in top)


# ------------------------------------------------------------ aging & eviction

def condense_old(entries, use_llm=True, now=None):
    """Merge recent-tier entries older than AGE_DAYS into fewer condensed
    ones (LLM). Returns a report line or None."""
    now = now or int(time.time())
    old = [e for e in entries if e.get("tier") == "recent"
           and now - e.get("created", now) > AGE_DAYS * 86400]
    if len(old) < 4 or not use_llm:
        return None
    want = math.ceil(len(old) / 3)
    prompt = (
        "These long-term memory entries of Ignis (a voice assistant that "
        "manages the user's coding agents) are aging and must be condensed. "
        "Merge them into at most %d entries, one sentence each, preserving "
        "the most durably useful content and dropping day-to-day noise. "
        'Reply ONLY with JSON: {"entries": [{"text": "...", '
        '"importance": 1-5}]}\n\nEntries:\n%s'
        % (want, "\n".join("- (importance %d, %s) %s"
                           % (e.get("importance", 3),
                              day_of(e.get("created", now)), e["text"])
                           for e in old)))
    try:
        parsed = extract_json(llm_cloud(prompt))
        merged = [it for it in (parsed or {}).get("entries", [])
                  if str(it.get("text", "")).strip()][:want]
        if not merged:
            raise ValueError("no entries in condensation reply")
    except Exception as e:
        log("condensation failed, keeping entries as-is: %s" % e)
        return None
    for e in old:
        entries.remove(e)
    nid = max([e.get("id", 0) for e in entries] or [0]) + 1
    oldest = min(e.get("created", now) for e in old)
    for it in merged:
        imp = it.get("importance", 3)
        imp = max(1, min(5, int(imp) if str(imp).lstrip("-").isdigit() else 3))
        entries.append({"id": nid, "created": oldest, "updated": now,
                        "text": str(it["text"]).strip()[:300],
                        "importance": imp, "tier": "condensed"})
        nid += 1
    return "condensed %d aged entries into %d" % (len(old), len(merged))


def evict(entries, now=None):
    """Evict stale/over-budget entries into the archival facts ledger.
    Pure Python — deterministic. Returns a report line or None."""
    now = now or int(time.time())
    victims = []
    # Stale: condensed long ago and not important enough to keep paying
    # prompt space for.
    for e in list(entries):
        if e.get("tier") == "condensed" and e.get("importance", 3) <= 3 \
                and now - e.get("updated", now) > STALE_DAYS * 86400:
            entries.remove(e)
            victims.append(e)
    # Over budget: shed the least relevant (low importance, then oldest).
    def score(e):
        age_days = (now - e.get("updated", now)) / 86400.0
        return e.get("importance", 3) - min(age_days / 30.0, 3.0)
    while entries and lt_chars(entries) > MAX_LT_CHARS:
        loser = min(entries, key=score)
        entries.remove(loser)
        victims.append(loser)
    if not victims:
        return None
    append_facts([{"topic": "faded memory",
                   "text": "%s (first remembered %s)"
                   % (e["text"], day_of(e.get("created", now)))}
                  for e in victims])
    return "evicted %d entries to the archive" % len(victims)


def compact(use_llm=True):
    """Age + evict the long-term store. Safe to run anytime."""
    entries = load_long_term()
    notes = [n for n in (condense_old(entries, use_llm=use_llm),
                         evict(entries)) if n]
    save_long_term(entries)
    return notes


# ----------------------------------------------------------------------- dream

DREAM_PROMPT = """You are the nightly memory consolidation ("dream") of Ignis, a voice assistant that manages coding agents for its user, akhil. Below are Ignis's current long-term memory and today's working memory (conversations and agent-task events). Reply ONLY with a JSON object:

{"summary": "<2-4 sentence narrative of the day, past tense>",
 "long_term": [{"text": "<one durable fact worth knowing weeks from now>", "importance": 1-5}],
 "facts": [{"topic": "<2-4 words>", "text": "<one specific detail worth archiving for later recall>"}],
 "revisions": [{"id": <id of an existing entry>, "action": "update"|"drop"|"reweight", "text": "<new one-sentence text, update only>", "importance": 1-5, "reason": "<why, grounded in today>"}]}

Rules:
- long_term: 0-5 items, one sentence each — only things with lasting value: user preferences and corrections, project state changes, recurring problems, decisions, lessons. NEVER repeat or rephrase anything already in the current long-term memory. Small talk and routine status checks do not belong here.
- facts: 0-10 items — specific details (names, task outcomes, numbers, error messages) that may matter for later recall but not for every conversation.
- Importance: 5 = user preference/standing instruction, 4 = significant project event or lesson, 3 = ordinary durable fact, 1-2 = marginal.
- revisions: 0-4 items — maintenance of EXISTING long-term entries (listed below with their ids), ONLY when today's working memory contradicts, supersedes, or duplicates one. "update" rewrites the entry to one current sentence (e.g. a preference reversed, project state moved on); "drop" retires an entry that no longer holds; "reweight" changes only its importance. Always give a short reason grounded in today's events. If two entries became redundant, update one and drop the other. An entry today said nothing about is left alone — when in doubt, do not revise.
- An uneventful day yields empty lists. Never invent anything not present below.

Current long-term memory:
%s

Today's working memory (oldest first):
%s"""


def apply_revisions(entries, revisions, now=None):
    """Apply the dream's revisions to existing long-term entries —
    conservatively: at most 4 per night, ids must exist, and nothing is
    destroyed (dropped/superseded text goes to the archival facts ledger).
    Returns human-readable lines describing what was applied."""
    now = now or int(time.time())
    applied = []
    by_id = {e.get("id"): e for e in entries}
    for r in (revisions or [])[:4]:
        try:
            e = by_id.get(int(r.get("id")))
        except (TypeError, ValueError):
            continue
        action = r.get("action")
        if e is None or action not in ("update", "drop", "reweight"):
            continue
        reason = str(r.get("reason", "")).strip()[:200] or "no reason given"
        imp = r.get("importance")
        imp = int(imp) if str(imp).lstrip("-").isdigit() else None
        imp = imp if imp is not None and 1 <= imp <= 5 else None
        if action == "drop":
            entries.remove(e)
            by_id.pop(e.get("id"), None)
            append_facts([{"topic": "retired memory",
                           "text": "%s (retired: %s)" % (e["text"], reason)}])
            applied.append("dropped id %d (%s): %s"
                           % (e["id"], reason, e["text"][:80]))
        elif action == "update":
            text = str(r.get("text", "")).strip()[:300]
            if not text or text.lower() == e["text"].lower():
                continue
            append_facts([{"topic": "superseded memory",
                           "text": "%s (superseded: %s)" % (e["text"], reason)}])
            applied.append("updated id %d (%s): %r -> %r"
                           % (e["id"], reason, e["text"][:60], text[:60]))
            e["text"] = text
            e["updated"] = now
            if imp is not None:
                e["importance"] = imp
        elif action == "reweight" and imp is not None \
                and imp != e.get("importance"):
            applied.append("reweighted id %d: %d -> %d (%s)"
                           % (e["id"], e.get("importance", 3), imp, reason))
            e["importance"] = imp
            e["updated"] = now
    return applied


def rotate_context(now=None):
    """Move context.jsonl records older than KEEP_SECONDS into the raw
    archive (grouped by day); keep the fresh tail for conversational
    continuity."""
    now = now or int(time.time())
    try:
        lines = open(CONTEXT_FILE).readlines()
    except OSError:
        return 0
    keep, moved = [], 0
    os.makedirs(RAW_DIR, exist_ok=True)
    by_day = {}
    for line in lines:
        try:
            ts = json.loads(line).get("ts", 0)
        except ValueError:
            continue
        if now - ts < KEEP_SECONDS:
            keep.append(line)
        else:
            by_day.setdefault(day_of(ts), []).append(line)
            moved += 1
    for day, dlines in by_day.items():
        with open(os.path.join(RAW_DIR, "context-%s.jsonl" % day), "a") as f:
            f.writelines(dlines)
    with open(CONTEXT_FILE + ".tmp", "w") as f:
        f.writelines(keep)
    os.replace(CONTEXT_FILE + ".tmp", CONTEXT_FILE)
    return moved


def dream():
    """The end-of-day consolidation. Returns a human-readable report."""
    now = int(time.time())
    day = day_of(now)
    records = working_records()
    notes = []
    added, facts, revised = [], [], []
    summary = ""
    if len(records) < 2:
        notes.append("an uneventful day — nothing to dream about")
    else:
        transcript = "\n".join(render_record(r, width=220)
                               for r in records)[-14000:]
        entries = load_long_term()
        prompt = DREAM_PROMPT % (render_for_dream(entries)
                                 or "(empty)", transcript)
        try:
            raw = llm_cloud(prompt, timeout=DREAM_TIMEOUT,
                            retries=DREAM_RETRIES)
            parsed = extract_json(raw) if raw else None
        except Exception as e:
            log("dream cloud call failed: %s" % e)
            parsed = None
        if not parsed:
            # Cloud gave nothing usable — consolidate with the resident
            # Qwen instead of skipping the night (provenance noted in the
            # archive report so a misremembering can be traced).
            log("dream: cloud failed, falling back to local qwen")
            raw = llm_local(prompt)
            parsed = extract_json(raw) if raw else None
            if parsed:
                notes.append("consolidated by the LOCAL model "
                             "(cloud %s failed)" % DREAM_MODEL)
        if not parsed:
            # A dream that misremembers is worse than none: abort, leave the
            # working memory in place, and let the next night retry.
            log("dream aborted: no usable reply from %s or local fallback"
                % DREAM_MODEL)
            return "The dream failed — no usable reply from the cloud " \
                   "model or the local fallback. Working memory left " \
                   "untouched for the next night."
        summary = str(parsed.get("summary", "")).strip()[:1200]
        revised = apply_revisions(entries, parsed.get("revisions"), now=now)
        added = add_long_term(entries, parsed.get("long_term") or [], now=now)
        save_long_term(entries)
        if revised:
            notes.append("revised %d long-term entr%s"
                         % (len(revised), "y" if len(revised) == 1 else "ies"))
        facts = [f for f in (parsed.get("facts") or [])
                 if str(f.get("text", "")).strip()]
        append_facts(facts, day=day)
        if summary:
            append_facts([{"topic": "day summary", "text": summary}], day=day)
        notes.append("digested %d working-memory records" % len(records))
    # STT flywheel: fold the day's mishear mining into the archive so
    # findings become recallable memory ("what does the mic mishear?")
    # and surface in the dream report. Independent of the LLM paths.
    try:
        mine = subprocess.run(
            [sys.executable, os.path.join(REPO, "scripts", "stt-mine.py"),
             "--days", "1", "--json"],
            capture_output=True, text=True, timeout=60)
        m = json.loads(mine.stdout) if mine.returncode == 0 else None
    except Exception:
        m = None
    if m and (m.get("suspected_mishears") or m.get("candidate_hotwords")):
        parts = []
        if m["suspected_mishears"]:
            parts.append("mishears: " + ", ".join(
                "%s->%s (x%d)" % (x["heard"], x["intended"], x["count"])
                for x in m["suspected_mishears"][:6]))
        if m["candidate_hotwords"]:
            parts.append("hotword candidates: " + ", ".join(
                x["word"] for x in m["candidate_hotwords"][:6]))
        append_facts([{"topic": "stt health",
                       "text": "; ".join(parts)
                       + " (%d command-path transcriptions)"
                       % m.get("command_path", 0)}], day=day)
        notes.append("stt mining: %d suspected mishears, %d hotword "
                     "candidates" % (len(m["suspected_mishears"]),
                                     len(m["candidate_hotwords"])))
    # Maintenance: age and evict regardless of how the day went.
    notes += compact(use_llm=True)
    moved = rotate_context(now)
    if moved:
        notes.append("rotated %d raw context records to the archive" % moved)
    save_state(dict(get_state(), last_dream_ts=now))
    # The dream report is itself archival memory.
    entries = load_long_term()
    os.makedirs(ARCHIVE_DIR, exist_ok=True)
    with open(os.path.join(ARCHIVE_DIR, "%s.md" % day), "a") as f:
        f.write("# Ignis dream — %s %s\n\n" % (day, time.strftime("%H:%M")))
        if summary:
            f.write("%s\n\n" % summary)
        if added:
            f.write("Written to long-term memory:\n%s\n\n" % "\n".join(
                "- (importance %d) %s" % (e["importance"], e["text"])
                for e in added))
        if revised:
            f.write("Long-term revisions:\n%s\n\n"
                    % "\n".join("- %s" % r for r in revised))
        if facts:
            f.write("Archived facts:\n%s\n\n" % "\n".join(
                "- %s: %s" % (fa.get("topic", "?"), fa.get("text", ""))
                for fa in facts))
        f.write("Maintenance: %s.\nLong-term store: %d entries, %d/%d "
                "chars.\n\n" % ("; ".join(notes) or "none",
                                len(entries), lt_chars(entries),
                                MAX_LT_CHARS))
    report = "Dream complete: %s." % "; ".join(notes)
    log(report)
    return report


# ------------------------------------------------------------------------- CLI

def main(argv):
    if not argv:
        print(__doc__)
        return 1
    cmd, args = argv[0], argv[1:]
    if cmd == "dream":
        print(dream())
    elif cmd == "render":
        print(memory_block() or "(memory is empty)")
    elif cmd == "recall":
        print(recall(" ".join(args)) or "(nothing relevant in the archive)")
    elif cmd == "compact":
        notes = compact(use_llm=False)
        print("; ".join(notes) or "nothing to compact")
    elif cmd == "status":
        entries = load_long_term()
        facts = 0
        try:
            facts = sum(1 for _ in open(FACTS_FILE))
        except OSError:
            pass
        print(json.dumps({
            "long_term_entries": len(entries),
            "long_term_chars": lt_chars(entries),
            "long_term_budget": MAX_LT_CHARS,
            "working_records": len(working_records()),
            "archived_facts": facts,
            "last_dream": get_state().get("last_dream_ts"),
        }, indent=1))
    else:
        print(__doc__)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
