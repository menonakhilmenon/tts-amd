#!/usr/bin/env python3
"""Voiceprint gate: open-mic speech that does not sound like the user is
dropped before Ignis acts on it (a TV, a video, someone else in the room).

Echo cancellation (scripts/ignis-aec.py) removes what the PC plays; this is
for the rest: sound the PC never sees, above all a TV running its own apps.

Model: ECAPA-TDNN speaker embeddings (speechbrain/spkrec-ecapa-voxceleb,
192-d, CPU, ~50 ms per segment). A segment's score is its cosine to the
centroid of the enrolled embeddings. Room test (9 synthetic voices through
the speakers, 6 lines enrolled each, plus 21 TV segments): centroid >= 0.45
accepted 1.5 % of other voices and 1.6 % of TV but rejected 26 % of the
enrolled voice's lines, so the threshold is set per user from their own
enrolment (`calibrate`); synthetic voices are less self-consistent than a
person.

Enrolment is automatic: a push-to-talk segment is the user by construction
(holding the button proves it), so ignis-web adds each one that transcribed
to something (>= 1 s) to the profile, newest MAX_EMB kept. Or enrol from
files / a recording with the CLI below.

Policy (IGNIS_VOICEPRINT, default auto):
  auto     shadow until >= MIN_ENROLL_S of speech is enrolled, then enforce
  enforce  open-mic segments scoring < IGNIS_VOICEPRINT_MIN are dropped
  shadow   score and log, never drop
  off      no model loaded
Push-to-talk is never gated. Every scored segment (both modes) goes to
<agents>/voiceprint/scores.jsonl, so the threshold can be calibrated on
real use: `ignis_voiceprint.py calibrate`.

    .venv/bin/python scripts/ignis_voiceprint.py status
    .venv/bin/python scripts/ignis_voiceprint.py record [--seconds 60]
    .venv/bin/python scripts/ignis_voiceprint.py enroll a.wav b.wav ...
    .venv/bin/python scripts/ignis_voiceprint.py score x.wav ...
    .venv/bin/python scripts/ignis_voiceprint.py calibrate | reset

The profile is biometric data: it stays in .voice (gitignored), never leaves
the machine.
"""

import fcntl
import glob
import json
import os
import sys
import threading
import time

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
AGENTS_DIR = os.environ.get("IGNIS_AGENTS_DIR",
                            os.path.join(REPO, ".voice", "agents"))
VP_DIR = os.environ.get("IGNIS_VOICEPRINT_DIR",
                        os.path.join(AGENTS_DIR, "voiceprint"))
MODE = os.environ.get("IGNIS_VOICEPRINT", "auto")
# 0.30: the user's real open-mic speech scored 0.41-0.54 on the first evening
# (lower than the 0.50-0.77 of the enrolment), and segments at 0.30-0.35 were
# dropped; the TV never passed 0.24 in calibration.
THRESH = float(os.environ.get("IGNIS_VOICEPRINT_MIN", "0.30"))
# Below MIN_SPEECH_S of (silence-trimmed) speech a segment is never dropped:
# on the user's enrolment, 1.5 s clips scored < 0.40 21 % of the time, 2 s
# clips ~never, and the TV never reached 0.35 at any length (2026-11-27).
MIN_SPEECH_S = float(os.environ.get("IGNIS_VOICEPRINT_MIN_SPEECH", "2.0"))
# 1..2 s of speech: dropped only below SHORT_MIN (the TV's short segments
# scored -0.06..0.23, 8/10 under 0.10; the user's 1.5 s clips 2/24 under it).
# Under 1 s nothing is judged.
SHORT_MIN = float(os.environ.get("IGNIS_VOICEPRINT_SHORT_MIN", "0.10"))
# Barge-in (open mic, over Ignis) is lenient: a false stop costs a sentence,
# a missed one leaves him talking over the user. At 0.25 the TV was never
# accepted; the user's 1 s / 1.5 s / 2 s clips were rejected 30 / 17 / 0 %.
BARGE_MIN = float(os.environ.get("IGNIS_VOICEPRINT_BARGE_MIN", "0.25"))
MIN_ENROLL_S = 20.0       # enrolled speech before auto starts enforcing
MIN_ENROLL_N = 5
MAX_EMB = 60
ENROLL_MIN_DUR = 1.0
SR = 16000
MODEL_ID = "speechbrain/spkrec-ecapa-voxceleb"
THREADS = int(os.environ.get("IGNIS_VOICEPRINT_THREADS", "2"))
SCORES_MAX = 2 * 1024 * 1024


def _float(samples):
    x = np.asarray(samples)
    return x.astype(np.float32) / 32768.0 if x.dtype == np.int16 \
        else x.astype(np.float32)


def _unit(v):
    v = np.asarray(v, dtype=np.float32).reshape(-1)
    n = float(np.linalg.norm(v))
    return v / n if n > 0 else v


def trim_span(x, frame=320):
    """(start, end) sample span from the first to the last frame within
    30 dB of the loudest (floor -50 dBFS), padded 100 ms. Segments carry a
    0.5 s lead-in and a 1.4 s silent tail; embedding them dilutes the voice."""
    n = len(x) // frame
    if n < 3:
        return 0, len(x)
    rms = np.sqrt(np.mean(x[:n * frame].reshape(n, frame) ** 2, axis=1) + 1e-12)
    db = 20 * np.log10(rms)
    on = np.nonzero(db > max(db.max() - 30, -50))[0]
    if not len(on):
        return 0, len(x)
    pad = 5
    return max(0, on[0] - pad) * frame, min(n, on[-1] + 1 + pad) * frame


def trim(x, frame=320):
    a, b = trim_span(x, frame)
    return x[a:b]


# Windowed scoring. With a TV talking non-stop the VAD never hears a gap, so
# the user's words land in one segment with the TV's and the whole-segment
# score is mostly TV ("Sounds good? I think this is better than..." 0.14,
# 2026-11-27). The segment's score is therefore the best of its whole-score
# and 1.5 s windows (hop 0.25 s); a segment that passes only on windows is
# cropped to them before STT. Offline (user's enrolment spliced between TV
# segments, 0.30): 1.2 s of the user kept 14/14, 0.7 s 13/14, TV alone 0/21,
# 9 other voices 0/50. 1.0 s windows let a TV segment reach 0.39.
WIN_S = 1.5
HOP_S = 0.25
MAX_WINDOWS = 64
CROP_PAD_S = 0.3


def knn_score(e, embs):
    """Cosine of unit vector e to the centroid of the enrolled embeddings.
    Beat top-3 kNN on 9 voices played through the room (2026-11-27): at
    equal false accepts it rejected fewer of the enrolled voice's lines."""
    if embs is None or not len(embs):
        return None
    c = _unit(np.mean(embs, axis=0))
    return float(c @ e)


def decide(score, enrolled_s, enrolled_n, mode=None, thresh=None):
    """-> (verdict, enforcing). verdict: 'you' | 'not-you' | 'unenrolled'.
    Only an enforcing 'not-you' drops the segment."""
    mode = mode or MODE
    thresh = THRESH if thresh is None else thresh
    ready = enrolled_s >= MIN_ENROLL_S and enrolled_n >= MIN_ENROLL_N
    enforcing = mode == "enforce" or (mode == "auto" and ready)
    if score is None or not ready and mode != "enforce":
        return "unenrolled", False
    return ("you" if score >= thresh else "not-you"), enforcing


class Voiceprint:
    def __init__(self, vp_dir=None, embedder=None):
        self.dir = vp_dir or VP_DIR
        self.profile_path = os.path.join(self.dir, "profile.npz")
        self.scores_path = os.path.join(self.dir, "scores.jsonl")
        self._embedder = embedder          # tests inject f(float32[]) -> vec
        self._model = None
        self._lock = threading.Lock()
        self._prof = None
        self._prof_mtime = None
        self.error = None

    # -------------------------------------------------------------- model
    def ready(self):
        return self._embedder is not None or self._model is not None

    def ensure(self):
        """Load the ECAPA model (CPU). Safe to call repeatedly; returns
        False (and sets .error) when it cannot load, so the caller fails
        open instead of going deaf."""
        if MODE == "off":
            return False
        if self.ready():
            return True
        with self._lock:
            if self.ready():
                return True
            try:
                import torch
                torch.set_num_threads(THREADS)
                from speechbrain.inference.speaker import EncoderClassifier
                snaps = glob.glob(os.path.expanduser(
                    "~/.cache/huggingface/hub/models--speechbrain--"
                    "spkrec-ecapa-voxceleb/snapshots/*/hyperparams.yaml"))
                src = os.path.dirname(snaps[0]) if snaps else MODEL_ID
                self._model = EncoderClassifier.from_hparams(
                    source=src,
                    savedir=os.path.expanduser("~/.cache/ignis-voiceprint/ecapa"),
                    run_opts={"device": "cpu"})
                self.error = None
                return True
            except Exception as e:                       # noqa: BLE001
                self.error = "%s: %s" % (type(e).__name__, e)
                return False

    def embed_many(self, chunks):
        """Equal-length float32 chunks -> [N, 192] unit vectors, one batch."""
        if self._embedder is not None:
            return np.stack([_unit(self._embedder(c)) for c in chunks])
        if not self.ensure():
            raise RuntimeError(self.error or "voiceprint model unavailable")
        import torch
        with torch.inference_mode():
            e = self._model.encode_batch(torch.from_numpy(np.stack(chunks)))
        e = e.reshape(len(chunks), -1).cpu().numpy()
        return e / np.maximum(np.linalg.norm(e, axis=1, keepdims=True), 1e-9)

    def embed(self, samples, trimmed=False):
        """int16 or float32 mono 16 kHz -> unit 192-d vector (silence
        trimmed first unless the caller already did)."""
        x = _float(samples)
        if not trimmed:
            x = trim(x)
        if self._embedder is not None:
            return _unit(self._embedder(x))
        if not self.ensure():
            raise RuntimeError(self.error or "voiceprint model unavailable")
        import torch
        with torch.inference_mode():
            e = self._model.encode_batch(torch.from_numpy(x)[None])
        return _unit(e.squeeze().cpu().numpy())

    # ------------------------------------------------------------ profile
    def profile(self):
        """(embs [N,192] unit, durs [N]) or (None, empty); re-read when the
        file changes (the CLI may enrol while ignis-web runs)."""
        try:
            m = os.path.getmtime(self.profile_path)
        except OSError:
            self._prof, self._prof_mtime = None, None
            return None, np.zeros(0)
        if m != self._prof_mtime:
            try:
                with np.load(self.profile_path) as z:
                    self._prof = (z["emb"].astype(np.float32), z["dur"])
                self._prof_mtime = m
            except (OSError, ValueError, KeyError):
                return None, np.zeros(0)
        return self._prof

    def enforcing(self, mode=None):
        """Would a non-matching open-mic segment be dropped right now?"""
        if (mode or MODE) == "off" or not self.ready():
            return False
        n, total = self.enrolled()
        return decide(1.0, total, n, mode)[1]

    def enrolled(self):
        embs, durs = self.profile()
        return (0, 0.0) if embs is None else (len(embs), float(np.sum(durs)))

    def _locked(self):
        os.makedirs(self.dir, exist_ok=True)
        f = open(os.path.join(self.dir, ".lock"), "a")   # append: never O_TRUNC
        fcntl.flock(f, fcntl.LOCK_EX)
        return f

    def enroll(self, emb, duration, source="ptt"):
        emb = _unit(emb)
        with self._locked():
            embs, durs = self.profile()
            if embs is None:
                embs, durs = np.zeros((0, len(emb)), np.float32), np.zeros(0)
            embs = np.vstack([embs, emb[None]])[-MAX_EMB:]
            durs = np.append(durs, float(duration))[-MAX_EMB:]
            tmp = self.profile_path + ".tmp.npz"
            np.savez(tmp, emb=embs, dur=durs)
            os.replace(tmp, self.profile_path)
        self.log({"event": "enroll", "dur": round(float(duration), 2),
                  "source": source, "n": int(len(embs))})
        return len(embs), float(np.sum(durs))

    def reset(self):
        with self._locked():
            for p in (self.profile_path,):
                if os.path.exists(p):
                    os.replace(p, p + ".bak")

    # ------------------------------------------------------------- checks
    def check(self, samples, duration, mode=None):
        """Score one segment. Returns {score, verdict, drop, speech, emb...};
        verdict 'short': too little speech to judge at THRESH (see
        MIN_SPEECH_S / SHORT_MIN), passed."""
        full = _float(samples)
        a, b = trim_span(full)
        x = full[a:b]
        speech = len(x) / SR
        emb = self.embed(x, trimmed=True)
        embs, durs = self.profile()
        n, total = (0, 0.0) if embs is None else (len(embs), float(np.sum(durs)))
        score = knn_score(emb, embs)
        crop = None
        W, H = int(WIN_S * SR), int(HOP_S * SR)
        if score is not None and score < THRESH and len(x) > W + H:
            starts = list(range(0, len(x) - W + 1, H))
            if len(starts) > MAX_WINDOWS:
                starts = starts[::(len(starts) + MAX_WINDOWS - 1) // MAX_WINDOWS]
            ws = self.embed_many([x[s:s + W] for s in starts])
            c = _unit(np.mean(embs, axis=0))
            sims = ws @ c
            best = int(np.argmax(sims))
            if sims[best] > score:
                score = float(sims[best])
                hit = [s for s, v in zip(starts, sims) if v >= THRESH]
                if hit:            # the user's part only, for STT
                    p = int(CROP_PAD_S * SR)
                    crop = (max(0, a + hit[0] - p), min(len(full), a + hit[-1] + W + p))
        verdict, enforcing = decide(score, total, n, mode)
        if verdict == "not-you" and speech < MIN_SPEECH_S and \
                (speech < 1.0 or score >= SHORT_MIN):
            verdict = "short"
        return {"score": None if score is None else round(score, 3),
                "verdict": verdict, "drop": enforcing and verdict == "not-you",
                "enforcing": enforcing, "enrolled_s": round(total, 1),
                "dur": round(float(duration), 2), "speech": round(speech, 2),
                "crop": crop, "emb": emb}

    def log(self, rec):
        rec = dict(rec, ts=round(time.time(), 2))
        rec.pop("emb", None)
        if rec.get("crop"):
            rec["crop"] = [round(rec["crop"][0] / SR, 2), round(rec["crop"][1] / SR, 2)]
        try:
            os.makedirs(self.dir, exist_ok=True)
            if os.path.exists(self.scores_path) and \
                    os.path.getsize(self.scores_path) > SCORES_MAX:
                os.replace(self.scores_path, self.scores_path + ".1")
            with open(self.scores_path, "a") as f:
                f.write(json.dumps(rec) + "\n")
        except OSError:
            pass


# ------------------------------------------------------------------ CLI

def _read16k(path):
    import soundfile as sf
    x, sr = sf.read(path, dtype="float32", always_2d=True)
    x = x.mean(1)
    if sr != SR:
        from scipy.signal import resample_poly
        from math import gcd
        g = gcd(sr, SR)
        x = resample_poly(x, SR // g, sr // g).astype(np.float32)
    return x


PROMPTS = [
    "Ignis, status report.",
    "Have Claude fix the failing tests in the TTS AMD project.",
    "Tell task two to run the linter before it commits.",
    "What did Locke say about the build?",
    "Remind me in twenty minutes to check the oven.",
    "Stop task three, and show me what it changed.",
    "How is the work on the web front end going?",
    "Never mind, cancel that reminder.",
    "List the projects you know about.",
    "Be quiet for a while, I'm on a call.",
    "Ask the Claude session in the memory branch to summarise its plan.",
    "Thank you, Ignis. That will be all for now.",
]


def main(argv):
    import argparse
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    e = sub.add_parser("enroll"); e.add_argument("wav", nargs="+")
    s = sub.add_parser("score"); s.add_argument("wav", nargs="+")
    r = sub.add_parser("record"); r.add_argument("--seconds", type=int, default=60)
    r.add_argument("--device", default=None, help="pulse source (default mic)")
    sub.add_parser("calibrate")
    sub.add_parser("reset")
    a = ap.parse_args(argv)
    vp = Voiceprint()
    if a.cmd == "status":
        n, total = vp.enrolled()
        verdict, enforcing = decide(1.0, total, n)
        print("profile: %d segments, %.0f s of speech (%s)" % (
            n, total, vp.profile_path))
        print("mode: %s -> %s; threshold %.2f" % (
            MODE, "enforcing" if enforcing else
            "shadow (enrol %.0f s / %d segments first)" % (MIN_ENROLL_S, MIN_ENROLL_N),
            THRESH))
        return 0
    if a.cmd == "reset":
        vp.reset()
        print("profile moved to %s.bak" % vp.profile_path)
        return 0
    if a.cmd == "enroll":
        for p in a.wav:
            x = (_read16k(p) * 32767).astype(np.int16)
            for piece in speech_pieces(x):
                n, total = vp.enroll(vp.embed(piece), len(piece) / SR, source="file")
            print("%s: profile now %d segments, %.0f s" % (p, *vp.enrolled()))
        return 0
    if a.cmd == "score":
        for p in a.wav:
            x = _read16k(p)
            r = vp.check(x, len(x) / SR)
            print("%-40s %.1fs score %s -> %s%s" % (
                os.path.basename(p), r["dur"], r["score"], r["verdict"],
                " (dropped)" if r["drop"] else ""))
        return 0
    if a.cmd == "record":
        return _record(vp, a.seconds, a.device)
    if a.cmd == "calibrate":
        return _calibrate(vp)
    return 2


def speech_pieces(x, lo=1.5, hi=4.0):
    """VAD segments of int16 audio, long ones cut into pieces of lo..hi s
    (people read prompts without the 1.4 s pause that ends a segment, and
    many short embeddings make a better profile than a few long ones)."""
    sys.path.insert(0, HERE)
    from ignis_segment import CHUNK, Segmenter
    seg = Segmenter()
    segs = []
    for i in range(0, len(x) - CHUNK, CHUNK):
        segs += [ev["samples"] for ev in seg.feed(x[i:i + CHUNK])
                 if ev["event"] == "segment"]
    out = []
    for s in segs:
        n = max(1, int(round(len(s) / SR / 3.0)))   # ~3 s each
        for p in np.array_split(s, n):
            if lo * SR <= len(p) <= hi * SR * 1.5:
                out.append(p)
    return out


def _record(vp, seconds, device):
    """Read the prompts aloud; each VAD segment of the recording is
    enrolled."""
    import subprocess
    import tempfile
    print("Pause the TV and anything else talking. Read these aloud, at your usual distance from the mic, for %d s:\n"
          % seconds)
    for p in PROMPTS:
        print("   " + p)
    print("\nrecording...", flush=True)
    with tempfile.NamedTemporaryFile(suffix=".wav", dir="/dev/shm") as f:
        cmd = ["parecord", "--rate=16000", "--channels=1", "--format=s16le",
               "--file-format=wav", f.name]
        if device:
            cmd.insert(1, "--device=" + device)
        p = subprocess.Popen(cmd)
        try:
            time.sleep(seconds)
        finally:
            p.terminate()
            p.wait()
        x = (_read16k(f.name) * 32767).astype(np.int16)
    # Kept (local, gitignored) so the threshold can be calibrated on it.
    import soundfile as sf
    os.makedirs(vp.dir, exist_ok=True)
    sf.write(os.path.join(vp.dir, "enroll-last.wav"), x, SR)
    got = 0
    for piece in speech_pieces(x):
        vp.enroll(vp.embed(piece), len(piece) / SR, source="record")
        got += 1
    n, total = vp.enrolled()
    print("enrolled %d segments; profile now %d segments, %.0f s" % (got, n, total))
    return 0 if got else 1


def _calibrate(vp):
    """Score distribution in scores.jsonl: push-to-talk (the user) vs open
    mic, and how many open-mic segments each threshold would drop."""
    recs = []
    for p in (vp.scores_path + ".1", vp.scores_path):
        try:
            with open(p) as f:
                recs += [json.loads(l) for l in f if l.strip()]
        except OSError:
            pass
    rows = [r for r in recs if r.get("score") is not None]
    ptt = sorted(r["score"] for r in rows if r.get("source") == "ptt")
    om = sorted(r["score"] for r in rows if r.get("source") != "ptt")
    q = lambda v, f: v[min(len(v) - 1, int(f * len(v)))] if v else None
    print("push-to-talk (you): n=%d  p5=%s median=%s" % (len(ptt), q(ptt, .05), q(ptt, .5)))
    print("open mic:           n=%d  p50=%s p95=%s" % (len(om), q(om, .5), q(om, .95)))
    for t in (0.25, 0.30, 0.35, 0.40, 0.45, 0.50):
        print("  threshold %.2f: drops %d/%d open-mic, would have dropped %d/%d push-to-talk"
              % (t, sum(s < t for s in om), len(om), sum(s < t for s in ptt), len(ptt)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
