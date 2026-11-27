#!/usr/bin/env python3
"""Ignis's MOUTH, measured: render sentences through the live SNAC daemon and
judge what came out — is every word recognisable, and does the level hold?

The listen side has stt-eval.py and web-eval.py. Nothing measured the speak
side, and the two complaints it gets are both properties of the audio, not of
any text a test could read:

  * "he is messing up a lot of words" — "tts-amd" came out as "titsund"
    (2026-11-26). Orpheus reads its prompt literally; an acronym, a file name
    or a Chinese model name is whatever the LM guesses.
  * "quiet when talking and then towards the end real loud" — level drift
    across one long generation. Playback (web/worklet-playback.js) has no gain
    stage, so the drift is in the synthesis.

So this does what the browser does: one `{"cmd":"speak"}` per sentence on
orpheus/.snac.sock, exactly as `scripts/ignis-web.py:_snac_stream` sends it,
and keeps the streamed PCM (s16le, 24 kHz) — the bytes the page plays, not
`save_wav`'s re-decode. Then, per clip:

  intelligibility  faster-whisper small.en, in-process, NO hotwords and NO
                   vocab fix: biasing toward the right word is exactly what
                   would hide a mispronunciation. WER against the canonical
                   text, plus every live-vocabulary term that did not come
                   back ("missing: ttsamd->its on").
  loudness         RMS dBFS in 250 ms windows over voiced windows only;
                   drift = median(last third) - median(first third), range of
                   the 1 s smoothed curve, clipped samples.
  pacing           duration vs words/2.6 s — a babble loop or truncation
                   shows up here before anyone listens.
  latency          wall time from request to first audio frame.

Output is house style — one `RESULT <name> PASS|FAIL <detail>` line per
assertion, then a table. Exit 0 only if every assertion passed.

    .venv/bin/python scripts/ignis-speak-eval.py               # full set
    .venv/bin/python scripts/ignis-speak-eval.py --only long   # drift set
    .venv/bin/python scripts/ignis-speak-eval.py --text "Qwen is ready." \
        --text "Chwen is ready."                               # A/B by ear+judge
    ... --raw          ask the daemon for NO normalisation and NO splitting
                       (the pre-2026-11-26 behaviour) for an in-place A/B
    ... --save DIR     keep the wavs for listening
    ... --repeat N     render each clip N times (Orpheus is stochastic)
    ... --fresh        ignore the render cache

Clips are cached in /tmp (override: IGNIS_SPEAK_EVAL_CACHE) keyed by text,
flags, and the daemon socket's mtime — a restarted daemon (new code) never
reuses an old render. Nothing is written under .voice/ or the repo.

The daemon must be running the code you want to measure: after editing
orpheus/speak.py or orpheus/pronounce.py, stop `speak.py serve` (it respawns
on the next speak, or start it with `_speak_raw`/this script).
"""

import argparse
import base64
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import time
import wave

import numpy as np

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "orpheus"))
from ipc import sock_recv_json, sock_send_json  # noqa: E402

# IGNIS_SNAC_SOCK: judge a daemon on another socket, e.g. a candidate voice
# (`orpheus/qtts.py serve --socket /dev/shm/qtts.sock`) beside the live one.
SNAC_SOCK = os.environ.get("IGNIS_SNAC_SOCK",
                           os.path.join(REPO, "orpheus", ".snac.sock"))
SNAC_LOG = os.path.join(REPO, "orpheus", ".snac-daemon.log")
RATE = 24000
CACHE = os.environ.get("IGNIS_SPEAK_EVAL_CACHE",
                       "/tmp/ignis-speak-eval-%d" % os.getuid())

# ----------------------------------------------------------------- the set
#
# Short sentences are about WORDS: each one is dense with the vocabulary Ignis
# actually says — project and model names, codenames, task numbers, file
# names, times. Long ones are about LEVEL: real replies he has spoken
# (context.jsonl / agentspeak.log), long enough for drift to show.

SHORT = [
    ("dispatch", "Very well. Setzer takes it — task 10, claude on tts-amd. "
                 "I shall report when it is done."),
    ("which-project", "Which project is that for — tts-amd, or another? "
                      "Say the name."),
    ("rinoa-qwen", "Rinoa (task 11) reports: the Qwen model is still the "
                   "fastest option."),
    ("qwen-glm", "The summarizer runs on Qwen locally; GLM in the cloud is "
                 "only the fallback."),
    ("file-snac", "Locke reports: I edited `scripts/ignis-ctl.py` and the "
                  "SNAC daemon restarted cleanly."),
    ("cor-stop", "Cor (task 12) is not running — nothing to stop."),
    ("opencode-time", "The opencode server restarted at 10:43, about twenty "
                      "minutes ago."),
    ("stt", "The STT confidence was low, so the clarifier asked first."),
    ("prompto", "Prompto finished: three files changed in the web folder, "
                "and two new tests pass."),
    ("status", "Good evening. All systems nominal — two tasks running, one "
               "awaiting your input."),
    ("failed", "Task 4 on tts-amd failed: the build exited with status 1."),
    ("reminder", "I've set a reminder for 7:30 pm to call the dentist."),
    ("aranea", "Shall I dispatch Aranea to investigate the Hugging Face "
               "models?"),
    ("markdown", "**Done.** Updated `web/app.js` and `docs/web-protocol.md` "
                 "— see the diff."),
    ("vram", "The RX 9070 XT has 16 GB of VRAM; Orpheus and Qwen both fit."),
]

LONG = [
    ("long-rinoa",
     "Rinoa (task 11) reports: I couldn't do live research: web search, page "
     "fetches and `curl` to Hugging Face were all blocked in this session. "
     "The candidate list below therefore comes from my own knowledge, which "
     "runs to about mid-2026. Anything released between July and November "
     "2026 is missing."),
    ("long-qwen",
     "The candidate model list is based on knowledge up to mid-2026, with "
     "post-July 2026 releases potentially missing. Qwen3.5-35B-A3B is the top "
     "candidate for swap, offering significant improvement with similar "
     "speed, though its Q4 file size may impact CPU load. <sigh> The new "
     "attention types on AMD remain unproven—shall I proceed with WebSearch "
     "to confirm the latest releases?"),
    ("long-status",
     "The session in the unknown project remains active with no recent "
     "interaction. The session in tts-amd responded moments ago, confirming "
     "continued activity. The session in tmp last responded a few minutes "
     "ago, consistent with prior status."),
    ("long-prose",
     "I have reviewed the morning's work. The first task finished cleanly "
     "and its tests pass. The second is still running, though it has been "
     "quiet for some time, so I would keep an eye on it. The third asked a "
     "question about the database schema an hour ago and is waiting for "
     "your answer. Nothing else requires your attention."),
]

# Live vocabulary, as CANONICAL tokens (see canon()). A clip whose reference
# contains one of these must give it back, or the sentence names it missing —
# these are the words a mispronunciation actually costs us.
VOCAB = {
    "ttsamd", "qwen", "glm", "snac", "stt", "opencode", "claude", "setzer",
    "rinoa", "locke", "cor", "prompto", "aranea", "orpheus", "vram",
    "ignis", "ctl", "app", "protocol", "hugging", "face", "gb",
}

# Spellings the judge may legitimately produce for one canonical term. Applied
# to BOTH reference and hypothesis, so the comparison is about sound, not
# orthography. Keep each alternative a plausible rendering of the RIGHT sound:
# "titsund" must never be in here.
ALIASES = [
    (r"\btts ?amd\b", "ttsamd"),
    (r"\b(?:q ?wen|chwen|kwen|quenn?|chuen|tchwen)\b", "qwen"),
    (r"\b(?:snac|snack|snak)\b", "snac"),
    (r"\bopen ?code\b", "opencode"),
    (r"\b(?:claude|clod|claud|clawed)\b", "claude"),   # clawed: a homophone
    (r"\b(?:cor|core|kor|corps)\b", "cor"),
    (r"\b(?:locke|lock|loch)\b", "locke"),
    (r"\b(?:setzer|setser|setza|setsa)\b", "setzer"),
    (r"\b(?:rinoah?|rinowa|renoah?|rino ah)\b", "rinoa"),
    (r"\b(?:aranea|arania|araneia)\b", "aranea"),
    (r"\b(?:ctl|control)\b", "ctl"),
    (r"\b(?:gb|gigabytes?|gigs?)\b", "gb"),
    (r"\b(?:ok|okay)\b", "okay"),
    # Judge-vocabulary limits, not mispronunciations: small.en snaps a
    # correctly said rare name to the nearest word it knows.
    (r"\bpronto\b", "prompto"),
    (r"\bweb ?search\b", "websearch"),
    (r"\bmid ?(\w+)", r"mid \1"),
]

ONES = ("zero one two three four five six seven eight nine ten eleven twelve "
        "thirteen fourteen fifteen sixteen seventeen eighteen nineteen").split()
TENS = "_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()


def num_words(n):
    if n < 20:
        return ONES[n]
    if n < 100:
        return TENS[n // 10] + ("" if n % 10 == 0 else " " + ONES[n % 10])
    if n < 1000:
        rest = n % 100
        return ONES[n // 100] + " hundred" + (" " + num_words(rest)
                                              if rest else "")
    if 1100 <= n <= 2099 and n % 100:          # years: 2026 -> twenty twenty six
        return num_words(n // 100) + " " + num_words(n % 100)
    if n < 10000:
        rest = n % 1000
        return ONES[n // 1000] + " thousand" + (" " + num_words(rest)
                                                if rest else "")
    return " ".join(ONES[int(d)] for d in str(n))


def canon(s):
    """Text -> comparable word list. Orthography-blind on purpose: "T-T-S AMD",
    "TTS-AMD" and "tts amd" are the same sound and must score the same; the
    question is only whether the SOUND was right."""
    s = re.sub(r"<[a-z]+>", " ", s)                        # emotion tags
    s = re.sub(r"([a-z])([A-Z])", r"\1 \2", s)            # IgnisCTL
    s = re.sub(r"(\w)\.(py|js|md|sh|json)\b", r"\1 dot \2", s, flags=re.I)
    s = s.replace("’", "'").lower()
    s = re.sub(r"(\d+):(\d\d)", lambda m: "%s %s" % (
        num_words(int(m.group(1))),
        num_words(int(m.group(2))) if m.group(2) != "00" else ""), s)
    s = re.sub(r"(\d+)(?:st|nd|rd|th)\b", r"\1", s)
    s = re.sub(r"\d+", lambda m: " " + num_words(int(m.group())) + " ", s)
    s = re.sub(r"\bp\.?m\.?\b", " pm ", s)
    s = re.sub(r"[^a-z' ]+", " ", s)
    s = s.replace("'", "")
    toks = s.split()
    # Runs of single letters are a spelled acronym: "t t s" -> "tts".
    def letter(i):
        t = toks[i]
        if len(t) != 1:
            return False
        if t not in ("a", "i"):
            return True
        # "a"/"i" are words, unless spelled among other letters ("a m d").
        return any(0 <= j < len(toks) and len(toks[j]) == 1
                   and toks[j] not in ("a", "i") for j in (i - 1, i + 1))

    out, run = [], []
    for i, t in enumerate(toks):
        if letter(i):
            run.append(t)
            continue
        if run:
            out.append("".join(run))
            run = []
        out.append(t)
    if run:
        out.append("".join(run))
    s = " ".join(out)
    for pat, rep in ALIASES:
        s = re.sub(pat, rep, s)
    # The judge writes British or American spelling at whim ("summariser").
    s = re.sub(r"\b(\w{3,}?)is(e|es|ed|er|ers|ing|ation)\b", r"\1iz\2", s)
    return s.split()


def reconcile(ref, hyp):
    """Merge adjacent words on either side whose concatenation is ONE word
    on the other: "web protocol"/"webprotocol", "hugging face"/"huggingface".
    Spacing is orthography, not pronunciation."""
    def merge(a, other):
        other, out, i = set(other), [], 0
        while i < len(a):
            if i + 1 < len(a) and a[i] + a[i + 1] in other:
                out.append(a[i] + a[i + 1])
                i += 2
            else:
                out.append(a[i])
                i += 1
        return out
    return merge(ref, hyp), merge(hyp, ref)


def align(ref, hyp):
    """Levenshtein with backtrace -> (errors, [(ref_word, heard or None)])."""
    R, H = len(ref), len(hyp)
    d = np.zeros((R + 1, H + 1), dtype=np.int32)
    d[:, 0] = np.arange(R + 1)
    d[0, :] = np.arange(H + 1)
    for i in range(1, R + 1):
        for j in range(1, H + 1):
            d[i, j] = min(d[i - 1, j] + 1, d[i, j - 1] + 1,
                          d[i - 1, j - 1] + (ref[i - 1] != hyp[j - 1]))
    i, j, bad = R, H, []
    while i > 0 or j > 0:
        if i and j and d[i, j] == d[i - 1, j - 1] + (ref[i - 1] != hyp[j - 1]):
            if ref[i - 1] != hyp[j - 1]:
                bad.append((ref[i - 1], hyp[j - 1]))
            i, j = i - 1, j - 1
        elif i and d[i, j] == d[i - 1, j] + 1:
            bad.append((ref[i - 1], None))
            i -= 1
        else:
            j -= 1
    return int(d[R, H]), bad[::-1]


# ----------------------------------------------------------------- rendering

def snac_alive():
    if not os.path.exists(SNAC_SOCK):
        return False
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(3)
        s.connect(SNAC_SOCK)
        sock_send_json(s, {"cmd": "ping"})
        r = sock_recv_json(s)
        s.close()
        return bool(r) and r.get("status") == "ok"
    except OSError:
        return False


HOST_VOICES = {"qwen3tts": "qtts.py", "pocket": "pocket.py"}


def ensure_snac(timeout=120):
    """ignis-web.py:_ensure_snac_blocking, minus the logging: the voice of
    IGNIS_TTS_ENGINE (default pocket). pocket/qwen3tts are host daemons;
    orpheus is ollama first, then `speak.py serve` inside the distrobox."""
    if snac_alive():
        return True
    engine = os.environ.get("IGNIS_TTS_ENGINE", "pocket")
    if engine in HOST_VOICES:
        print("starting the %s voice daemon..." % engine, file=sys.stderr)
        env = dict(os.environ)
        env.pop("HSA_OVERRIDE_GFX_VERSION", None)
        with open(SNAC_LOG, "a") as logf:
            subprocess.Popen([os.path.join(REPO, ".venv", "bin", "python"),
                              os.path.join(REPO, "orpheus", HOST_VOICES[engine]),
                              "serve"], stdout=logf, stderr=logf, env=env,
                             stdin=subprocess.DEVNULL, start_new_session=True)
        t0 = time.time()
        while time.time() - t0 < timeout:
            time.sleep(0.5)
            if snac_alive():
                return True
        return False
    if subprocess.run(["curl", "-sf", "http://localhost:8000/api/tags"],
                      capture_output=True).returncode != 0:
        print("starting ollama...", file=sys.stderr)
        subprocess.run([os.path.join(REPO, "scripts", "ollama.sh"),
                        "start-ollama"], capture_output=True, timeout=180)
    print("starting SNAC daemon...", file=sys.stderr)
    py = os.path.join(REPO, ".venv", "bin", "python")
    with open(SNAC_LOG, "a") as logf:              # append, never truncate
        subprocess.Popen([os.path.join(REPO, "scripts", "dbox.sh"), "run",
                          "%s %s serve" % (py, os.path.join(REPO, "orpheus",
                                                            "speak.py"))],
                         stdout=logf, stderr=logf, stdin=subprocess.DEVNULL,
                         start_new_session=True)
    t0 = time.time()
    while time.time() - t0 < timeout:
        time.sleep(0.5)
        if snac_alive():
            return True
    return False


def render(text, raw=False):
    """One speak request, as the browser path sends it. Returns
    (pcm int16 array, first-audio seconds, total seconds, status lines)."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(300)
    s.connect(SNAC_SOCK)
    req = {"cmd": "speak", "text": text, "voice": "ignis",
           "frames_per_chunk": 10}
    if raw:
        req.update(normalize=False, split=False)
    t0 = time.time()
    sock_send_json(s, req)
    chunks, first, notes = [], None, []
    try:
        while True:
            m = sock_recv_json(s)
            if m is None:
                break
            k = m.get("type")
            if k == "audio":
                if first is None:
                    first = time.time() - t0
                chunks.append(base64.b64decode(m["data"]))
            elif k == "status" and "guard" in m.get("msg", ""):
                notes.append(m["msg"])
            elif k == "done":
                break
            elif k == "error":
                notes.append("error: %s" % m.get("msg"))
                break
    finally:
        s.close()
    pcm = np.frombuffer(b"".join(chunks), dtype="<i2")
    return pcm, first, time.time() - t0, notes


def cache_key(text, raw):
    try:
        ident = os.stat(SNAC_SOCK).st_mtime_ns      # new daemon, new key
    except OSError:
        ident = 0
    return hashlib.sha1(json.dumps([text, raw, ident]).encode()).hexdigest()[:16]


def get_clip(text, raw, fresh, rep):
    os.makedirs(CACHE, exist_ok=True)
    base = os.path.join(CACHE, "%s-%d" % (cache_key(text, raw), rep))
    if not fresh and os.path.exists(base + ".json"):
        meta = json.load(open(base + ".json"))
        pcm = np.fromfile(base + ".pcm", dtype="<i2")
        return pcm, meta["first"], meta["total"], meta["notes"], True
    pcm, first, total, notes = render(text, raw)
    tmp = base + ".%d.tmp" % os.getpid()
    pcm.tofile(tmp)
    os.replace(tmp, base + ".pcm")
    with open(tmp, "w") as f:
        json.dump({"text": text, "first": first, "total": total,
                   "notes": notes}, f)
    os.replace(tmp, base + ".json")
    return pcm, first, total, notes, False


# ----------------------------------------------------------------- judging

def loudness(pcm):
    """Voiced-window level profile. Returns dict of the envelope numbers."""
    x = pcm.astype(np.float32) / 32768.0
    win = RATE // 4                                     # 250 ms
    n = len(x) // win
    if n < 2:
        return None
    rms = np.sqrt(np.mean(x[:n * win].reshape(n, win) ** 2, axis=1) + 1e-12)
    db = 20 * np.log10(rms)
    gate = max(db.max() - 30.0, -50.0)                 # drop silence/pauses
    v = db[db > gate]
    if len(v) < 3:
        return None
    third = max(1, len(v) // 3)
    first, last = float(np.median(v[:third])), float(np.median(v[-third:]))
    # Longest internal pause: consecutive windows under the gate, between
    # the first and last voiced window. Splitting into per-sentence
    # generations must not open audible holes between sentences.
    on = np.where(db > gate)[0]
    gaps, run = 0, 0
    for a in db[on[0]:on[-1] + 1] if len(on) else []:
        run = run + 1 if a <= gate else 0
        gaps = max(gaps, run)
    k = 4                                               # 1 s smoothing
    sm = np.convolve(v, np.ones(k) / k, mode="valid") if len(v) >= k else v
    return {
        "db": float(np.median(v)),
        "first": first, "last": last, "drift": last - first,
        "range": float(sm.max() - sm.min()),
        "peak": float(np.abs(x).max()),
        "clip": int(np.sum(np.abs(pcm.astype(np.int32)) >= 32700)),
        "curve": [round(float(a), 1) for a in v],
        "voiced_s": len(v) / 4.0,
        "pause": gaps / 4.0,
    }


_model = None


def judge(pcm):
    global _model
    if _model is None:
        from faster_whisper import WhisperModel
        _model = WhisperModel("small.en", device="cpu", compute_type="int8")
    # faster-whisper accepts a float32 16 kHz array; resample 24k -> 16k.
    x = pcm.astype(np.float32) / 32768.0
    n16 = int(len(x) * 16000 / RATE)
    x16 = np.interp(np.linspace(0, len(x) - 1, n16), np.arange(len(x)),
                    x).astype(np.float32)
    segs, _ = _model.transcribe(x16, language="en", beam_size=5,
                                vad_filter=False, condition_on_previous_text=False)
    return " ".join(s.text.strip() for s in segs).strip()


def spoken_reference(text):
    """What the sentence SHOULD sound like: the text minus markup. Deliberately
    not the normaliser's output — judging against our own rewrite would only
    test that the rewrite is self-consistent."""
    t = re.sub(r"[`*_#]", "", text)
    t = re.sub(r"(\w)\.(py|js|md|sh|json)\b", r"\1 dot \2", t)
    t = t.replace("/", " ").replace("-", " ")
    return t


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--only", choices=["short", "long"])
    ap.add_argument("--name", action="append", help="run only these clips")
    ap.add_argument("--text", action="append", help="ad-hoc sentence(s)")
    ap.add_argument("--raw", action="store_true",
                    help="ask the daemon for no normalisation / no splitting")
    ap.add_argument("--save", metavar="DIR", help="write wavs here")
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--fresh", action="store_true")
    ap.add_argument("--curve", action="store_true",
                    help="print each clip's voiced dB curve")
    ap.add_argument("--max-drift", type=float, default=5.0)
    ap.add_argument("--max-wer", type=float, default=0.25)
    args = ap.parse_args()

    if args.text:
        items = [("adhoc%d" % i, t) for i, t in enumerate(args.text)]
    else:
        items = (SHORT if args.only != "long" else []) + \
                (LONG if args.only != "short" else [])
        if args.name:
            items = [it for it in items if it[0] in args.name]
    if not ensure_snac():
        print("RESULT snac-daemon FAIL could not start", flush=True)
        return 1

    rows, fails = [], 0

    def result(name, ok, detail):
        nonlocal fails
        fails += 0 if ok else 1
        print("RESULT %s %s %s" % (name, "PASS" if ok else "FAIL", detail),
              flush=True)

    for name, text in items:
        for rep in range(args.repeat):
            tag = name if args.repeat == 1 else "%s#%d" % (name, rep)
            pcm, first, total, notes, cached = get_clip(text, args.raw,
                                                        args.fresh, rep)
            if args.save:
                os.makedirs(args.save, exist_ok=True)
                with wave.open(os.path.join(args.save, tag + ".wav"), "wb") as w:
                    w.setnchannels(1)
                    w.setsampwidth(2)
                    w.setframerate(RATE)
                    w.writeframes(pcm.tobytes())
            dur = len(pcm) / RATE
            ref = canon(spoken_reference(text))
            hyp_text = judge(pcm) if len(pcm) else ""
            hyp = canon(hyp_text)
            ref, hyp = reconcile(ref, hyp)
            errs, bad = align(ref, hyp)
            wer = errs / max(1, len(ref))
            missing = ["%s->%s" % (r, h or "_") for r, h in bad if r in VOCAB]
            lv = loudness(pcm)
            expect = len(ref) / 2.6
            ratio = dur / expect if expect else 0

            result("%s-audio" % tag, dur > 0.3 and not any(
                n.startswith("error") for n in notes),
                "%.1fs %s" % (dur, "; ".join(notes)))
            result("%s-words" % tag, wer <= args.max_wer and not missing,
                   "wer=%.2f missing=[%s] heard=%r" % (
                       wer, ", ".join(missing), hyp_text[:160]))
            if lv:
                # Drift is asserted only where it means something: in a
                # 4-second question the last third IS the falling final
                # phrase, and that is prosody, not a gain fault.
                long_enough = lv["voiced_s"] >= 8
                result("%s-level" % tag,
                       (abs(lv["drift"]) <= args.max_drift or not long_enough)
                       and lv["clip"] == 0 and lv["pause"] <= 1.5,
                       "drift=%+.1fdB%s range=%.1fdB median=%.1fdBFS clip=%d "
                       "pause=%.2fs" % (lv["drift"], "" if long_enough else
                                        "(short,unasserted)", lv["range"],
                                        lv["db"], lv["clip"], lv["pause"]))
            result("%s-pace" % tag, 0.5 <= ratio <= 2.0,
                   "%.1fs for %d words (x%.2f of 2.6 w/s)"
                   % (dur, len(ref), ratio))
            if args.curve and lv:
                print("  curve %s: %s" % (tag, " ".join(
                    "%.0f" % c for c in lv["curve"])), file=sys.stderr)
            rows.append((tag, dur, ratio, first, wer, lv, missing, cached,
                         total / dur if dur else 0))

    print()
    print("%-16s %6s %5s %6s %5s %5s %7s %6s %6s %4s  %s" % (
        "clip", "dur", "pace", "first", "rtf", "wer", "drift", "range",
        "pause", "clip", "missing vocab"))
    for tag, dur, ratio, first, wer, lv, missing, cached, rtf in rows:
        print("%-16s %5.1fs %5.2f %5.2fs %5.2f %5.2f %+6.1fdB %5.1fdB %5.2fs "
              "%4d  %s%s" % (
            tag, dur, ratio, first or 0, rtf, wer,
            lv["drift"] if lv else 0, lv["range"] if lv else 0,
            lv["pause"] if lv else 0,
            lv["clip"] if lv else 0, ", ".join(missing),
            "" if not cached else "  (cached)"))
    if rows:
        w = [r[4] for r in rows]
        dr = [abs(r[5]["drift"]) for r in rows
              if r[5] and r[5]["voiced_s"] >= 8]
        fl = [r[3] for r in rows if r[3] and not r[7]]
        print("\nmean wer %.3f | mean |drift| %.1f dB, max %.1f dB | "
              "vocab misses %d | first audio median %s"
              " (drift over clips with >=8 s voiced)"
              % (np.mean(w), np.mean(dr) if dr else 0, max(dr) if dr else 0,
                 sum(len(r[6]) for r in rows),
                 "%.2fs" % np.median(fl) if fl else "n/a (cached)"))
    print("%d failed" % fails)
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
