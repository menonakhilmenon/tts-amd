"""Text -> what the voice should be TOLD to say.

A TTS voice reads its prompt literally and guesses at anything it has not
heard: "tts-amd" came out as "titsund" (2026-11-26), "Qwen" as "Quinn",
"Rinoa" as "Reno". This is the one place that rewrites text for the ear,
applied by every voice daemon (`speak.py`, and `voiced.py` for qtts/pocket,
each passing its voice name), so every producer — agentspeak, ignis-ctl,
hooks, reminders, the web page — gets it without knowing it exists. Callers
keep logging and displaying the ORIGINAL text; only the audio changes.

Word respellings are data: orpheus/lexicon.toml, the pronunciation
dictionary, with per-voice and before/after-context entries and the evidence
for each. Choose an entry by rendering the candidates on the live voice and
keeping the one the judge hears (`scripts/ignis-lexicon.py ab`), not by
guessing; keep it short, since every entry also applies where it is not
wanted unless its context says otherwise.

`split_sentences` cuts long text into generation-sized pieces, so one bad
stretch (a babble loop, a GenGuard cut) costs a sentence, not the reply.
"""

import os
import re
import sys

# Orpheus's own paralinguistic tags; anything else in <> is markup.
TAGS = {"laugh", "chuckle", "sigh", "cough", "sniffle", "groan", "yawn",
        "gasp"}

# Word respellings live in orpheus/lexicon.toml (the pronunciation dictionary:
# per voice, with optional before/after context), re-read when it changes.
LEXICON_PATH = os.environ.get(
    "IGNIS_LEXICON", os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                  "lexicon.toml"))


class Entry:
    def __init__(self, d):
        if ("word" in d) == ("pattern" in d):
            raise ValueError("entry needs exactly one of word/pattern: %r" % d)
        if "say" not in d:
            raise ValueError("entry has no 'say': %r" % d)
        flags = 0 if d.get("case") else re.I
        src = d.get("pattern") or r"\b%s\b" % re.escape(d["word"])
        self.rx = re.compile(src, flags)
        self.say = d["say"]
        self.voices = set(d.get("voices") or ())
        self.before = re.compile(d["before"] + r"\Z", re.I) if d.get("before") else None
        self.after = re.compile(r"\A" + d["after"], re.I) if d.get("after") else None
        self.d = d

    def applies(self, voice):
        return not self.voices or voice in self.voices

    def sub(self, text):
        """Replace every match whose surroundings satisfy before/after."""
        def rep(m):
            if self.before and not self.before.search(text, 0, m.start()):
                return m.group(0)
            if self.after and not self.after.match(text[m.end():]):
                return m.group(0)
            return m.expand(self.say)
        return self.rx.sub(rep, text)


def load_lexicon_text(text):
    import tomllib
    return [Entry(d) for d in tomllib.loads(text).get("entry", [])]


def load_lexicon(path):
    with open(path, encoding="utf-8") as f:
        return load_lexicon_text(f.read())


_lex = {"mtime": None, "entries": []}


def lexicon():
    """The dictionary, re-read when the file's mtime changes. A broken edit
    keeps the last good copy (and says so once) rather than silencing the
    voice or speaking raw text."""
    try:
        mt = os.stat(LEXICON_PATH).st_mtime_ns
    except OSError:
        return _lex["entries"]
    if mt != _lex["mtime"]:
        _lex["mtime"] = mt
        try:
            _lex["entries"] = load_lexicon(LEXICON_PATH)
        except Exception as e:
            print("pronounce: %s ignored, keeping the last good copy: %s"
                  % (LEXICON_PATH, e), file=sys.stderr, flush=True)
    return _lex["entries"]


# Token shapes, not words: model-size / quant tokens "35B" "A3B" "Q4_K_M"
# otherwise read as letters+digits. Applied after the dictionary.
_TOKENS = [(re.compile(p), r) for p, r in (
    (r"\b[Qq](\d)(?:_[A-Za-z0-9]+)+\b", r"Q\1"),
    (r"\bA(\d+)B\b", r"A \1 B"),
    (r"\b(\d+(?:\.\d+)?)B\b", r"\1 B"),
)]

# File extensions said the way a person reads them aloud.
EXT = {"py": "P Y", "js": "J S", "ts": "T S", "md": "M D", "sh": "S H",
       "json": "Jason", "jsonl": "Jason L", "txt": "text", "html": "H T M L",
       "css": "C S S", "yaml": "yaml", "yml": "yaml", "toml": "toml",
       "wav": "wave", "log": "log", "service": "service"}
_FILE = re.compile(r"(?<![\w/.])((?:[\w.-]+/)*)([\w-]+)\.(%s)\b"
                   % "|".join(sorted(EXT, key=len, reverse=True)))


def _file(m):
    stem = m.group(2).replace("_", " ").replace("-", " ")
    # "ignis-ctl" -> "ignis C T L": short consonant-only parts are
    # abbreviations, spelled; real words stay words.
    stem = " ".join(" ".join(p.upper()) if len(p) <= 4 and
                    not re.search(r"[aeiouy]", p, re.I) else p
                    for p in stem.split())
    return "%s dot %s" % (stem, EXT[m.group(3)])


def normalize(text: str, voice: str | None = None) -> str:
    """Rewrite text for the ear. `voice` (orpheus / pocket / qwen3tts) picks
    the dictionary entries restricted to that voice; None applies only the
    entries for every voice."""
    t = text
    # Markdown: links keep their words, code fences and emphasis go.
    t = re.sub(r"```.*?```", " ", t, flags=re.S)
    t = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", t)
    t = re.sub(r"https?://\S+", "a link", t)
    t = re.sub(r"(\*\*|__|`|~~)", "", t)
    t = re.sub(r"(?m)^\s*(#+|[-*+]|\d+\.)\s+", "", t)
    t = re.sub(r"(?<!\w)\*(\S[^*]*?)\*(?!\w)", r"\1", t)
    # Tags: Orpheus's own survive, anything else is markup.
    t = re.sub(r"<(/?)([a-zA-Z_]+)[^>]*>",
               lambda m: m.group(0) if m.group(2).lower() in TAGS
               and not m.group(1) else " ", t)
    t = _FILE.sub(_file, t)
    # Hyphens inside a token that carries digits are separators, not a
    # compound: "Qwen3.5-35B-A3B" is three names, "mid-2026" two words.
    t = re.sub(r"[\w.]*\d[\w.]*(?:-[\w.]+)+|[\w.]+(?:-[\w.]*\d[\w.]*)+",
               lambda m: m.group(0).replace("-", " "), t)
    for e in lexicon():
        if e.applies(voice):
            t = e.sub(t)
    for rx, rep in _TOKENS:
        t = rx.sub(rep, t)
    t = re.sub(r"\s+([.,;:!?])", r"\1", t)
    return re.sub(r"\s+", " ", t).strip()


# A sentence ends at . ! ? (optionally closed by a quote/bracket) followed by
# whitespace — but not after a lone initial or a common abbreviation.
_END = re.compile(r"(?<=[.!?])[\"')\]]?\s+")
_ABBR = re.compile(r"(?:\b(?:Mr|Mrs|Ms|Dr|St|vs|etc|e\.g|i\.e|approx)|"
                   r"\b[A-Z])\.$")


def split_sentences(text: str, min_chars: int = 40,
                    max_chars: int = 220) -> list[str]:
    """Generation-sized pieces. Short sentences are merged forward (each
    generation costs a fresh first-chunk wait inside the daemon, and a run
    of two-word generations sounds chopped); a sentence longer than
    max_chars is cut at its last comma/semicolon/dash before the limit."""
    raw, start = [], 0
    for m in _END.finditer(text):
        piece = text[start:m.start()].strip()
        if piece and _ABBR.search(piece):
            continue
        raw.append(text[start:m.end()].strip())
        start = m.end()
    if text[start:].strip():
        raw.append(text[start:].strip())

    pieces = []
    for s in raw:
        while len(s) > max_chars:
            cut = max(s.rfind(c, 0, max_chars) for c in (", ", "; ", " — ",
                                                         ": "))
            if cut < min_chars:
                break
            pieces.append(s[:cut + 1].strip())
            s = s[cut + 1:].strip()
        pieces.append(s)

    out = []
    for s in pieces:
        if out and (len(out[-1]) < min_chars or len(s) < min_chars // 2) \
                and len(out[-1]) + len(s) < max_chars:
            out[-1] = out[-1] + " " + s
        else:
            out.append(s)
    return out or [text]


if __name__ == "__main__":
    import sys
    src = " ".join(sys.argv[1:]) or sys.stdin.read()
    n = normalize(src)
    print(n)
    for s in split_sentences(n):
        print("  |", s)
