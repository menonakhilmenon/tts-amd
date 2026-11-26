#!/usr/bin/env python3
"""Speak commands at Ignis with generated audio and check what he DOES.

The listen side of the audio eval (the speak side, what Ignis sounds like, is
scripts/ignis-speak-eval.py). Each scenario in scripts/ignis_eval_scenarios.py
is a sandbox seed — tasks, focus, recent conversation — plus turns a user
says. Every turn is:

  1. rendered to speech in a voice that is NOT Ignis's (piper; Orpheus's own
     voice flatters the recogniser, it is what the STT eval already used),
     resampled to the 16 kHz the browser sends, optionally with noise;
  2. transcribed in-process exactly as the STT daemon does for the web path
     (same model, beam 5, vad off, the live hotword bias built from the
     SANDBOX's codenames and projects, then fix_vocab);
  3. handed with its Whisper scores to the real `ignis-ctl.py handle()`
     (scripts/ignis_eval_driver.py) — noise gates, clarifier, pending-question
     merge, route, bind — which records the op it would run and runs nothing.

`--oracle` also runs the scenario on the exact written text, so a failure is
attributed: wrong with perfect text is the BRAIN, right on text but wrong on
audio is the EAR.

Run under the project venv (piper, faster-whisper, numpy):

    .venv/bin/python scripts/ignis-listen-eval.py              # everything
    .venv/bin/python scripts/ignis-listen-eval.py -s correction-goes-to-focused-task -v
    .venv/bin/python scripts/ignis-listen-eval.py --oracle --repeat 3
    .venv/bin/python scripts/ignis-listen-eval.py --voices all --snr 20
    .venv/bin/python scripts/ignis-listen-eval.py --list

The router and clarifier are LLMs, so one pass is one sample: `--repeat N`
runs each scenario N times and reports the pass rate. They run on the smart
local model (ollama :8000), which must be reachable.

Output: one `RESULT <name> PASS|FAIL|XFAIL|XPASS <detail>` line per
scenario-turn (validate-web.sh's shape), a summary, exit 0 only if nothing
FAILed. Nothing is written under .voice/: audio is cached in
$XDG_RUNTIME_DIR/ignis-eval (tmpfs), sandboxes are temp dirs.
"""

import argparse
import fnmatch
import hashlib
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import wave

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(REPO, "orpheus"))

import ignis_eval_scenarios  # noqa: E402

DRIVER = os.path.join(HERE, "ignis_eval_driver.py")
CACHE = os.path.join(os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir(),
                     "ignis-eval", "listen")
LIVE_MEMORY = os.path.join(REPO, ".voice", "agents", "memory", "long-term.json")
STT_RATE = 16000

# Voices that are not Ignis. lessac ships with the install; the others are
# fetched on demand by --voices (one ~60 MB onnx each, HF cache).
PIPER_REPO = "rhasspy/piper-voices"
VOICES = {
    "lessac": "en/en_US/lessac/medium/en_US-lessac-medium",
    "ryan": "en/en_US/ryan/medium/en_US-ryan-medium",
    "alan": "en/en_GB/alan/medium/en_GB-alan-medium",
    "joe": "en/en_US/joe/medium/en_US-joe-medium",
}
LOCAL_LESSAC = os.path.expanduser("~/.local/share/piper/en_US-lessac-medium.onnx")


def err(*a):
    print(*a, file=sys.stderr, flush=True)


# ------------------------------------------------------------------ voices

_voice_cache = {}


def piper_voice(name):
    if name in _voice_cache:
        return _voice_cache[name]
    from piper import PiperVoice
    path = LOCAL_LESSAC if name == "lessac" and os.path.exists(LOCAL_LESSAC) \
        else None
    if path is None:
        from huggingface_hub import hf_hub_download
        stem = VOICES[name]
        path = hf_hub_download(PIPER_REPO, stem + ".onnx")
        hf_hub_download(PIPER_REPO, stem + ".onnx.json")
    v = PiperVoice.load(path)
    _voice_cache[name] = v
    return v


def resample(x, src, dst):
    if src == dst:
        return x
    n = int(round(len(x) * dst / src))
    t = np.linspace(0, len(x) - 1, n)
    return np.interp(t, np.arange(len(x)), x).astype(np.float32)


def render(text, voice, snr=None, gain_db=0.0):
    """text -> 16 kHz mono float32 speech, cached by everything that shapes
    it. 300 ms of lead silence stands in for the web segmenter's preroll."""
    key = hashlib.sha1(json.dumps([text, voice, snr, gain_db]).encode()
                       ).hexdigest()[:16]
    os.makedirs(CACHE, exist_ok=True)
    path = os.path.join(CACHE, "%s-%s.wav" % (voice, key))
    if os.path.exists(path):
        return path
    v = piper_voice(voice)
    tmp = path + ".%d.raw.wav" % os.getpid()
    with wave.open(tmp, "wb") as w:
        v.synthesize_wav(text, w)
    with wave.open(tmp, "rb") as w:
        sr = w.getframerate()
        x = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    os.remove(tmp)
    x = resample(x.astype(np.float32) / 32768.0, sr, STT_RATE)
    x *= 10 ** (gain_db / 20.0)
    pad = np.zeros(int(0.3 * STT_RATE), dtype=np.float32)
    x = np.concatenate([pad, x, pad])
    if snr is not None:
        rng = np.random.default_rng(int(key[:8], 16))
        p_sig = float(np.mean(x[x != 0] ** 2)) if np.any(x) else 1e-6
        # Pink-ish noise (a room, a fan), not white hiss.
        white = rng.standard_normal(len(x)).astype(np.float32)
        pink = np.cumsum(white)
        pink -= np.convolve(pink, np.ones(400) / 400, mode="same")
        pink /= (np.std(pink) + 1e-9)
        x = x + pink * np.sqrt(p_sig / (10 ** (snr / 10.0)))
    x = np.clip(x, -1, 1)
    out = path + ".%d.tmp" % os.getpid()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(STT_RATE)
        w.writeframes((x * 32767).astype(np.int16).tobytes())
    os.replace(out, path)
    return path


# --------------------------------------------------------------------- ear

class Ear:
    """The STT daemon's web path, in-process: no socket, and nothing written
    to the live stt-last.json / stt-history.jsonl."""

    def __init__(self, model_name, engine="whisper"):
        self.tr = importlib.import_module("transcribe")
        self.engine = engine
        if engine == "parakeet":
            import sherpa_onnx
            d = self.tr.PARAKEET_DIR
            self.model = sherpa_onnx.OfflineRecognizer.from_transducer(
                encoder=os.path.join(d, "encoder.int8.onnx"),
                decoder=os.path.join(d, "decoder.int8.onnx"),
                joiner=os.path.join(d, "joiner.int8.onnx"),
                tokens=os.path.join(d, "tokens.txt"),
                model_type="nemo_transducer", num_threads=4)
            return
        from faster_whisper import WhisperModel
        self.model = WhisperModel(model_name, device="cpu",
                                  compute_type="int8")

    def hear(self, wav, agents_dir):
        self.tr.AGENTS_DIR = agents_dir
        try:
            hot = self.tr.build_hotwords("")
        except Exception:
            hot = ""
        if self.engine == "parakeet":
            # The daemon's own decode; parakeet reports no whisper-scale
            # scores, so the gates see None exactly as they do live.
            text, _, _ = self.tr.SttDaemon._decode_parakeet(self, wav)
            if os.environ.get("IGNIS_STT_FIX", "1") != "0":
                text, _ = self.tr.fix_vocab(text, hot)
            return {"text": text, "conf": None, "comp": None, "nos": None}
        segs, info = self.model.transcribe(
            wav, language="en", beam_size=5, vad_filter=False,
            vad_parameters={"min_silence_duration_ms": 300},
            hotwords=hot or None)
        segs = list(segs)
        text = " ".join(s.text.strip() for s in segs).strip()
        wsum = sum(s.end - s.start for s in segs)
        conf = (sum(s.avg_logprob * (s.end - s.start) for s in segs) / wsum
                if wsum else None)
        comp = max((s.compression_ratio for s in segs), default=None)
        nos = max((s.no_speech_prob for s in segs), default=None)
        if os.environ.get("IGNIS_STT_FIX", "1") != "0":
            text, _ = self.tr.fix_vocab(text, hot)
        r = lambda v: None if v is None else round(v, 3)  # noqa: E731
        return {"text": text, "conf": r(conf), "comp": r(comp), "nos": r(nos)}


def words(s):
    return re.sub(r"[^a-z0-9' ]+", " ", s.lower().replace("-", " ")).split()


def wer(ref, hyp):
    r, h = words(ref), words(hyp)
    d = list(range(len(h) + 1))
    for i in range(1, len(r) + 1):
        prev, d[0] = d[0], i
        for j in range(1, len(h) + 1):
            cur = min(d[j] + 1, d[j - 1] + 1,
                      prev + (r[i - 1] != h[j - 1]))
            prev, d[j] = d[j], cur
    return d[len(h)] / max(1, len(r))


# ----------------------------------------------------------------- sandbox

def seed_sandbox(seed, live_pid):
    root = tempfile.mkdtemp(prefix="ignis-listen-")
    agents = os.path.join(root, "agents")
    reg = os.path.join(root, "reg")
    os.makedirs(os.path.join(agents, "jobs"))
    os.makedirs(os.path.join(agents, "memory"))
    os.makedirs(os.path.join(reg, "registry"))
    now = int(time.time())
    for j in seed.get("jobs", []):
        rec = {"id": j["id"], "agent": j.get("agent", "claude"),
               "project": j.get("project", "tts-amd"),
               "dir": j.get("dir", os.path.join(os.path.expanduser("~"),
                                                j.get("project", "tts-amd"))),
               "prompt": j.get("prompt", ""), "status": j["status"],
               "perm": "edits", "name": j.get("name"),
               "started": now - j.get("age", 60),
               "updated": now - min(j.get("age", 60), 20),
               "pid": live_pid if j["status"] == "running" else 1,
               "session_id": j.get("session_id",
                                   "%08d-0000-4000-8000-000000000000"
                                   % j["id"])}
        if j.get("last_message"):
            rec["last_message"] = j["last_message"]
        with open(os.path.join(agents, "jobs", "job-%d.json" % j["id"]),
                  "w") as f:
            json.dump(rec, f)
    if seed.get("focus") is not None:
        with open(os.path.join(agents, "focus.json"), "w") as f:
            json.dump({"job_id": seed["focus"], "ts": now}, f)
    for s in seed.get("sessions", []):
        rec = {"dir": os.path.join(os.path.expanduser("~"),
                                   s.get("project", "tts-amd")),
               "status": s.get("status", "idle"), "kind": s.get("kind",
                                                               "claude"),
               "session_id": s["sid"], "updated": now - 30}
        if s.get("last_reply"):
            rec["last_reply"] = s["last_reply"]
        with open(os.path.join(reg, "registry", "%s-%s.json"
                               % (rec["kind"], s["sid"])), "w") as f:
            json.dump(rec, f)
    ctx = seed.get("context", [])
    with open(os.path.join(agents, "context.jsonl"), "w") as f:
        for i, c in enumerate(ctx):
            ts = now - 15 * (len(ctx) - i)
            if isinstance(c, dict):
                f.write(json.dumps(dict(c, ts=ts)) + "\n")
            else:
                f.write(json.dumps({"ts": ts, "user": c[0],
                                    "ignis": c[1]}) + "\n")
    # Long-term memory shapes the clarifier's repairs live; a copy keeps the
    # test honest without letting it write to the real one.
    if os.path.exists(LIVE_MEMORY) and not seed.get("no_memory"):
        shutil.copy(LIVE_MEMORY, os.path.join(agents, "memory"))
    return root, agents, reg


def run_driver(turns, agents, reg):
    env = dict(os.environ, IGNIS_AGENTS_DIR=agents, IGNIS_REGISTRY_ROOT=reg)
    p = subprocess.run(["python3", DRIVER], input=json.dumps({"turns": turns}),
                       capture_output=True, text=True, env=env, timeout=600)
    if p.returncode != 0:
        raise RuntimeError("driver failed: %s" % p.stderr[-2000:])
    return json.loads(p.stdout)["turns"]


# ----------------------------------------------------------- expectations

def _match_val(want, got):
    if isinstance(want, str) and "*" in want:
        return isinstance(got, str) and fnmatch.fnmatch(got, want)
    return want == got


def check(expect, res):
    """-> list of reasons it failed (empty = pass)."""
    why = []
    stage = res.get("stage")
    if "not_op" in expect and res.get("op") in expect["not_op"]:
        why.append("bound forbidden %s" % res.get("op"))
    if "stage" in expect and stage != expect["stage"]:
        why.append("stage %s, wanted %s" % (stage, expect["stage"]))
    if "op" in expect:
        if res.get("op") != expect["op"]:
            why.append("op %s, wanted %s" % (res.get("op") or stage,
                                             expect["op"]))
        else:
            args = res.get("args") or {}
            for k, v in expect.get("args", {}).items():
                if not _match_val(v, args.get(k)):
                    why.append("%s=%r, wanted %r" % (k, args.get(k), v))
    if "any" in expect and not any(not check(e, res) for e in expect["any"]):
        why.append("none of %d alternatives held" % len(expect["any"]))
    return why


def describe(res):
    if res.get("stage") == "op":
        return "%s %s" % (res.get("op"), json.dumps(res.get("args"),
                                                    sort_keys=True))
    if res.get("stage") in ("ask", "refuse"):
        return "%s: %s" % (res["stage"], (res.get("reply") or "")[:90])
    return res.get("stage") or "?"


# -------------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("-s", "--scenario", action="append",
                    help="run only these (glob ok); repeatable")
    ap.add_argument("--voices", default="lessac",
                    help="comma list of %s, or 'all'" % ",".join(VOICES))
    ap.add_argument("--snr", type=float, default=None,
                    help="add pink noise at this SNR in dB")
    ap.add_argument("--gain", type=float, default=0.0,
                    help="scale the speech by this many dB (quiet talker)")
    ap.add_argument("--oracle", action="store_true",
                    help="also run on the written text to attribute failures")
    ap.add_argument("--text-only", action="store_true",
                    help="skip audio entirely: brain only")
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--stt-model", default=os.environ.get("STT_MODEL",
                                                          "small"))
    ap.add_argument("--stt-engine", choices=("whisper", "parakeet"),
                    default=os.environ.get("STT_ENGINE", "whisper"))
    ap.add_argument("--json", help="write every turn's full result here")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("-v", "--verbose", action="store_true",
                    help="print the clarifier rewrite and reply per turn")
    a = ap.parse_args()

    scen = ignis_eval_scenarios.SCENARIOS
    if a.list:
        for s in scen:
            print("%-38s %s" % (s["name"], "[gap] " if s.get("gap") else ""))
        return 0
    if a.scenario:
        scen = [s for s in scen
                if any(fnmatch.fnmatch(s["name"], g) for g in a.scenario)]
        if not scen:
            err("no scenario matches %s" % a.scenario)
            return 2

    voices = list(VOICES) if a.voices == "all" else a.voices.split(",")
    modes = [] if a.text_only else ["audio:" + v for v in voices]
    if a.oracle or a.text_only:
        modes.append("text")

    ear = None if a.text_only else Ear(a.stt_model, a.stt_engine)
    # One live pid every "running" seed job points at, so a liveness check in
    # a binder sees a running task.
    sleeper = subprocess.Popen(["sleep", "3600"])
    tally = {}     # (scenario, turn, mode) -> [pass bools]
    rows = []      # every result, for --json
    stt_wer = {}
    try:
        for rep in range(a.repeat):
            for s in scen:
                for mode in modes:
                    root, agents, reg = seed_sandbox(s.get("seed", {}),
                                                     sleeper.pid)
                    try:
                        turns = []
                        for t in s["turns"]:
                            if mode == "text":
                                turns.append({"text": t["say"],
                                              "conf": t.get("conf")})
                                continue
                            wav = render(t["say"], mode.split(":")[1],
                                         a.snr, a.gain)
                            h = ear.hear(wav, agents)
                            w = wer(t["say"], h["text"])
                            stt_wer.setdefault(mode, []).append(w)
                            turns.append(dict(h, wer=round(w, 3)))
                        res = run_driver(turns, agents, reg)
                    finally:
                        shutil.rmtree(root, ignore_errors=True)
                    for i, (t, r, heard) in enumerate(zip(s["turns"], res,
                                                          turns)):
                        why = check(t["expect"], r)
                        name = s["name"] + ("" if len(s["turns"]) == 1
                                            else "#%d" % (i + 1))
                        tally.setdefault((name, mode, bool(s.get("gap"))),
                                         []).append(not why)
                        rows.append({"scenario": name, "mode": mode,
                                     "rep": rep, "said": t["say"],
                                     "heard": heard.get("text"),
                                     "stt": heard, "pass": not why,
                                     "why": why, "result": r})
                        if a.verbose or why:
                            err("  %-40s %-13s %s" % (
                                name, mode, "ok" if not why
                                else "FAIL " + "; ".join(why)))
                            if mode != "text":
                                err("      heard: %r (conf %s, wer %.2f)"
                                    % (heard["text"], heard.get("conf"),
                                       heard.get("wer", 0)))
                            if r.get("clarified"):
                                err("      %s" % r["clarified"][:200])
                            err("      -> %s" % describe(r))
    finally:
        sleeper.kill()

    failed = 0
    for (name, mode, gap), oks in tally.items():
        n, k = len(oks), sum(oks)
        rate = "%d/%d" % (k, n)
        if gap:
            verdict = "XPASS" if k == n else "XFAIL"
        else:
            verdict = "PASS" if k == n else "FAIL"
            failed += k != n
        last = [r for r in rows if r["scenario"] == name
                and r["mode"] == mode][-1]
        print("RESULT %s[%s] %s %s %s" % (name, mode, verdict, rate,
                                          describe(last["result"])))

    print()
    for mode in modes:
        cells = [oks for (n, m, g), oks in tally.items()
                 if m == mode and not g]
        k = sum(sum(c) for c in cells)
        n = sum(len(c) for c in cells)
        line = "%-14s routing %3d/%-3d (%.0f%%)" % (mode, k, n,
                                                   100.0 * k / max(1, n))
        if mode in stt_wer:
            line += "   STT WER %.1f%%" % (100 * np.mean(stt_wer[mode]))
        ms = [r["result"].get("ms") for r in rows if r["mode"] == mode
              and r["result"].get("ms") is not None]
        if ms:
            line += "   think p50 %.1fs p90 %.1fs" % (
                np.percentile(ms, 50) / 1000, np.percentile(ms, 90) / 1000)
        print(line)
    if "text" in modes and len(modes) > 1:
        # Attribution: a turn that fails on audio but passes on text was lost
        # in the ear; one that fails on text too is the brain.
        ear_lost = sorted({n for (n, m, g), oks in tally.items()
                           if m != "text" and not all(oks) and not g
                           and all(tally.get((n, "text", g), [False]))})
        if ear_lost:
            print("lost in STT (text passes, audio fails): "
                  + ", ".join(ear_lost))
    if a.json:
        with open(a.json, "w") as f:
            json.dump(rows, f, indent=1)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
