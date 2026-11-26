"""Text -> what Orpheus should be TOLD to say.

Orpheus reads its prompt literally and guesses at anything it has not heard:
"tts-amd" came out as "titsund" (2026-11-26), "Qwen" as "Quinn", "Rinoa" as
"Reno". This is the one place that rewrites text for the ear, applied by the
SNAC daemon (`speak.py:_handle_speak`) and the local `stream_speak`, so every
producer — agentspeak, ignis-ctl, hooks, reminders, the web page — gets it
without knowing it exists. Callers keep logging and displaying the ORIGINAL
text; only the audio changes.

Every LEXICON entry was chosen with `scripts/ignis-speak-eval.py --repeat 3
--text ...` (judge: faster-whisper small.en, no hotwords), not by guessing:
the comment on each is the evidence. Add a word the same way — render the
candidates, keep the one the judge hears — and keep the table short: every
entry is a respelling that will also be applied where it is not wanted.

`split_sentences` cuts long text into generation-sized pieces, so one bad
stretch (a babble loop, a GenGuard cut) costs a sentence, not the reply.
"""

import re

# Orpheus's own paralinguistic tags; anything else in <> is markup.
TAGS = {"laugh", "chuckle", "sigh", "cough", "sniffle", "groan", "yawn",
        "gasp"}

# (pattern, replacement, flags). Order matters: specific before general.
LEXICON = [
    # tts-amd: raw 0/3 ("Tersan", "EARN", "Ta-Sand"); "T T S A M D" 2/3 and
    # drawn out (pace x1.6); "T.T.S. A.M.D." 2/3; "TTS AMD" 3/3 at x1.1.
    (r"\btts[-_ ]amd\b", "TTS AMD", re.I),
    # Qwen: raw 1/3 ("Clen", "Quinn"); "Chwen" 1/3 ("Dwen", "Tren");
    # "Q-wen" 0/3 ("QN", "Q1"); "Kwen" 3/3. Also eats the glued version
    # number: "Qwen3.5" -> "Kwen 3.5".
    (r"\bqwen(?=\d)", "Kwen ", re.I),
    (r"\bqwen\b", "Kwen", re.I),
    # Codenames (scripts/ignis-ctl.py's pool). Setzer: raw 0/3 ("Sancer",
    # "sensor", "Satsuh"), "Set-zer" 1/3, "Setser" 2/3. Rinoa: raw 0/3
    # ("Reno" x3), "Rin-oh-ah" 2/3, "Rinoah" 3/3. Cor/Core both 3/3 — kept
    # as "Core" so a lone "Cor" cannot be read as an abbreviation.
    (r"\bSetzer\b", "Setser", 0),
    (r"\bRinoa\b", "Rinoah", 0),
    (r"\bCor\b", "Core", 0),
    (r"\bopencode\b", "open code", re.I),
    (r"\bollama\b", "oh llama", re.I),
    # Model-size / quant tokens: "35B" "A3B" "Q4_K_M" read as letters+digits.
    (r"\b[Qq](\d)(?:_[A-Za-z0-9]+)+\b", r"Q\1", 0),
    (r"\bA(\d+)B\b", r"A \1 B", 0),
    (r"\b(\d+(?:\.\d+)?)B\b", r"\1 B", 0),
]
_LEX = [(re.compile(p, f), r) for p, r, f in LEXICON]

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


def normalize(text: str) -> str:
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
    for rx, rep in _LEX:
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
