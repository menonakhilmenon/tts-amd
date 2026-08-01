"""The media/hallucination noise heuristic — THE single copy.

Used by ignis-handsfree.py (wake + conversation gates), ignis-ctl.py
(handle() front gate, which also covers hotkey/CLI entry) and
stt-mine.py (mining hygiene). Import it, never copy it: three
hand-synced copies drifted within days of each other — the controller
and miner hard-coded -0.9 while the listener honored IGNIS_NOISE_CONF,
so tuning the env var silently retuned only one gate of three.

Stdlib only, deliberately: stt-mine runs on host python3 (no numpy),
the listener runs in the project venv, ignis-ctl on host python3.

History of the checks (each one bought with a live incident):
- Phrase repetition: Whisper hallucination loops repeat one phrase at
  HIGH confidence ("Rydia, Desktop" x40 scored -0.17, 2026-07-18) —
  confidence gates never see them.
- Hotword salad: Whisper regurgitates its own bias vocabulary as a
  comma-list ("Ignis, amd, Orpheus, Whisper, ollama, ..." woke him
  2026-07-18 21:17; all-unique words at high conf defeat the other
  checks). 4 all-single fields after "Ignis, Rydia, Lulu, Desktop"
  kept recurring near the conf line (afd6501). No human utterance is
  4+ comma fields of (nearly all) single words.
- Confidence floor: overheard media through room acoustics transcribes
  at -0.9..-4.5 vs clean commands >= -0.6 (2026-07-18 evening).
- Model signals (2026-07-21, captured by the STT daemon since same
  day): degenerate repetition compresses hugely — 2.4 is the stock
  Whisper hallucination threshold ("ehehehe..." scored avg_logprob
  -0.049 and sailed past every confidence gate; its compression_ratio
  flags it instantly). Text decoded from non-speech audio carries a
  high no_speech_prob; paired with a mediocre confidence so a soft
  real command is never dropped on no_speech alone.
"""
import os
import re

NOISE_CONF = float(os.environ.get("IGNIS_NOISE_CONF", "-0.9"))
NOISE_COMP = float(os.environ.get("IGNIS_NOISE_COMP", "2.4"))
NOISE_NO_SPEECH = float(os.environ.get("IGNIS_NOISE_NO_SPEECH", "0.6"))


def looks_like_noise(text, conf, comp=None, no_speech=None):
    """True when a transcript reads as overheard media or a Whisper
    hallucination rather than the user. comp/no_speech are the
    per-utterance worst-segment compression_ratio and no_speech_prob
    from the STT daemon — optional, since older history rows and
    degraded paths don't have them."""
    words = re.findall(r"[\w']+", text.lower())
    if len(words) >= 10 and len(set(words)) / len(words) < 0.4:
        return True
    fields = [f for f in (p.strip() for p in text.split(",")) if f]
    if len(fields) >= 4:
        single = sum(1 for f in fields if len(f.split()) == 1)
        if single >= 0.8 * len(fields):
            return True
    if comp is not None and comp > NOISE_COMP:
        return True
    if no_speech is not None and no_speech > NOISE_NO_SPEECH \
            and (conf is None or conf <= -0.5):
        return True
    return conf is not None and conf <= NOISE_CONF
