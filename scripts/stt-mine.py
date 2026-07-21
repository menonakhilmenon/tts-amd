#!/usr/bin/env python3
"""Mine .voice/stt-history.jsonl for STT failure patterns.

The history log (written by the transcribe daemon since 2026-07-17)
records every transcription with confidence and a source tag. This
tool turns it into actionable signal:

  - suspected mishears: command-path words within edit distance 1-2 of
    a known vocabulary word (clod->claude, open code->opencode)
  - low-confidence command utterances (clarifier load, retrain fodder)
  - candidate hotwords: recurring unknown words in command-path text
  - wake-scan vs command volume (how much STT goes to background media)

Run anywhere python3 exists (stdlib only):
  scripts/stt-mine.py [--days N] [--json]

Part of the self-improvement loop: run it periodically, feed confirmed
mishears into stt-eval-sentences.txt and STATIC_HOTWORDS in
orpheus/transcribe.py.
"""

import json
import os
import re
import sys
import time
from collections import Counter

REPO = "/var/mnt/hdd/tts-amd"
HISTORY = os.path.join(REPO, ".voice", "stt-history.jsonl")
PROJECTS = os.path.expanduser("~/.config/voicemode/projects")

# Words the pipeline cares about (superset of STATIC_HOTWORDS in
# orpheus/transcribe.py plus spoken forms).
VOCAB = {
    "claude", "opencode", "ignis", "tts-amd", "orpheus", "whisper",
    "ollama", "qwen", "voicemode", "distrobox", "worktree", "prompto",
    "gladiolus", "noctis", "locke", "systemd", "github", "rebase",
}
# Common words that sit within edit distance 2 of vocab but are almost
# always legitimate English — never flag them.
SAFE = {
    "cloud", "clause", "clod", "close", "cloned", "clone", "ignite",
    "ignore", "locker", "lock", "locked", "look", "rock", "queen",
    "when", "then", "wen", "quinn", "whispers", "whispered", "olive",
    "lama", "llama", "rework", "network", "reba", "debase", "octopus",
}
# ...except these, which ARE the observed mishears of vocab words —
# flag them even though they are dictionary words. Sourced from real
# logs; extend as mining confirms new ones.
KNOWN_MISHEARS = {
    "clod": "claude", "clawed": "claude", "clot": "claude",
    "clota": "claude", "justing": "testing",
}
WORD = re.compile(r"[a-z][a-z0-9-]+")
DICT = "/usr/share/dict/words"


def english_words():
    """Lowercased system lexicon — ordinary English is not a hotword
    candidate; codenames and project names won't be in it. Empty set
    (no filtering... i.e. flag everything unknown) if the dict is
    missing."""
    try:
        with open(DICT) as f:
            return {w.strip().lower() for w in f if w.strip().isalpha()}
    except OSError:
        return set()


def looks_like_noise(text, conf):
    """Stdlib copy of the media-noise heuristic in ignis-handsfree.py /
    ignis-ctl.py (this tool must run on host python3, which can't import
    the handsfree module — it needs numpy). Keep the three checks in
    sync: phrase repetition, hotword salad, confidence floor."""
    words = re.findall(r"[\w']+", text.lower())
    if len(words) >= 10 and len(set(words)) / len(words) < 0.4:
        return True
    fields = [f for f in (p.strip() for p in text.split(",")) if f]
    if len(fields) >= 4:
        single = sum(1 for f in fields if len(f.split()) == 1)
        if single >= 0.8 * len(fields):
            return True
    return conf is not None and conf <= -0.9


def edit_distance(a, b, cap=3):
    if abs(len(a) - len(b)) >= cap:
        return cap
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[-1] + 1,
                           prev[j - 1] + (ca != cb)))
        if min(cur) >= cap:
            return cap
        prev = cur
    return prev[-1]


def load(days):
    cutoff = time.time() - days * 86400
    rows = []
    for path in (HISTORY + ".1", HISTORY):
        try:
            with open(path) as f:
                for line in f:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if r.get("ts", 0) >= cutoff:
                        rows.append(r)
        except OSError:
            pass
    return rows


def main():
    days = 7
    if "--days" in sys.argv:
        days = int(sys.argv[sys.argv.index("--days") + 1])
    rows = load(days)
    if not rows:
        sys.exit("no history rows in the last %d days (%s)"
                 % (days, HISTORY))

    # Empty source = the daemon's own test/eval replays (validate suite,
    # stt-eval) — the same synthetic clip repeated dozens of times poisons
    # frequency counts ("justing" hit #1 with 38 copies, 2026-07-20).
    test_rows = [r for r in rows if r.get("source", "") == ""]
    # "cli" = hotkey/CLI dictation (listen --source cli, 2026-07-21) —
    # the cleanest command-shaped corpus there is; before the tag it was
    # indistinguishable from test replays and thrown away.
    cmd_rows = [r for r in rows if r.get("source") in
                ("followup", "converse", "command", "cli")]
    wake_rows = [r for r in rows if r.get("source") == "wake-scan"]
    # History logs BEFORE the noise gates drop a segment, so media-heavy
    # days flood the command path with overheard dialogue (735 converse
    # rows on 2026-07-20, nearly all TV — top "candidate hotword" was a
    # media codename with 199 uses). Mine only what the gates would keep.
    noisy = [r for r in cmd_rows
             if looks_like_noise(r.get("text", ""), r.get("avg_logprob"))]
    cmd_rows = [r for r in cmd_rows if r not in noisy]

    # Suspected mishears + candidate hotwords, command path only.
    lexicon = english_words()
    mishears = Counter()
    unknown = Counter()
    for r in cmd_rows:
        for w in WORD.findall(r.get("text", "").lower()):
            if w in KNOWN_MISHEARS:
                mishears[(w, KNOWN_MISHEARS[w])] += 1
                continue
            if w in VOCAB or w in SAFE or len(w) < 4:
                continue
            best = min(VOCAB, key=lambda v: edit_distance(w, v))
            d = edit_distance(w, best)
            if d == 1 or (d == 2 and len(w) >= 6):
                mishears[(w, best)] += 1
            elif len(w) >= 5 and w not in lexicon:
                unknown[w] += 1

    low_conf = sorted(
        (r for r in cmd_rows
         if r.get("avg_logprob") is not None and r["avg_logprob"] < -0.5),
        key=lambda r: r["avg_logprob"])[:15]

    report = {
        "days": days,
        "total": len(rows),
        "wake_scan": len(wake_rows),
        "command_path": len(cmd_rows),
        "command_noise_dropped": len(noisy),
        "test_replays": len(test_rows),
        "suspected_mishears": [
            {"heard": h, "intended": i, "count": c}
            for (h, i), c in mishears.most_common(20)],
        "low_confidence_commands": [
            {"text": r["text"][:90], "avg_logprob": r["avg_logprob"],
             "source": r.get("source", "")} for r in low_conf],
        "candidate_hotwords": [
            {"word": w, "count": c}
            for w, c in unknown.most_common(15) if c >= 3],
    }
    if "--json" in sys.argv:
        print(json.dumps(report, indent=2))
        return

    print("stt-mine: %d transcriptions in %dd (%d wake-scan, %d command-path;"
          " excluded %d media-noise + %d test replays)"
          % (report["total"], days, report["wake_scan"],
             report["command_path"], report["command_noise_dropped"],
             report["test_replays"]))
    if report["suspected_mishears"]:
        print("\nSuspected mishears (heard -> intended, count):")
        for m in report["suspected_mishears"]:
            print("  %-18s -> %-12s %3d" % (m["heard"], m["intended"],
                                            m["count"]))
    if report["low_confidence_commands"]:
        print("\nLow-confidence command utterances:")
        for r in report["low_confidence_commands"]:
            print("  %6.2f  [%s] %s" % (r["avg_logprob"], r["source"],
                                        r["text"]))
    if report["candidate_hotwords"]:
        print("\nRecurring unknown words (candidate hotwords, >=3 uses):")
        for w in report["candidate_hotwords"]:
            print("  %-20s %3d" % (w["word"], w["count"]))
    if not (report["suspected_mishears"] or report["low_confidence_commands"]
            or report["candidate_hotwords"]):
        print("\nNothing suspicious — clean corpus.")


if __name__ == "__main__":
    main()
