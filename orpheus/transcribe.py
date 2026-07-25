#!/usr/bin/env python3
"""Local speech-to-text — one-shot CLI and daemon mode.

Two engines: faster-whisper (default) and sherpa-onnx Parakeet TDT
(STT_ENGINE=parakeet, opt-in — see ENGINE_DEFAULT). Both run on CPU
(int8) so the GPU stays free for Orpheus TTS. Mirrors the SNAC
daemon pattern in speak.py: `transcribe.py serve` listens on a Unix socket,
one-shot mode auto-starts the daemon and sends the request to it.

Protocol (length-prefixed JSON, see ipc.py):
  {"cmd": "ping"}                          -> {"type": "pong", "status": "ok"}
  {"cmd": "transcribe", "path": "/x.wav"}  -> {"type": "done", "text": "...",
                                               "duration": 3.2, "elapsed": 0.4,
                                               "hotwords": "claude, ..."}

Every request is biased toward the live vocabulary (agent names, active
task codenames, project names) via faster-whisper hotwords — rebuilt per
request from the agent registry, so new dispatches are covered without a
daemon restart. Callers may append their own via {"hotwords": "a, b"}.
"""

import argparse
import json
import os
import signal
import socket
import subprocess
import sys
import time

from ipc import ping, sock_recv_json, sock_send_json

SOCKET_DEFAULT = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".stt.sock")
MODEL_DEFAULT = os.environ.get("STT_MODEL", "small")

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# Engine: "whisper" (faster-whisper, production default) or "parakeet"
# (sherpa-onnx NeMo transducer — 2026-07-25 synthetic eval: 5.6% WER /
# 87% vocab recall / 0.08s per clip vs whisper-small's 9.8% / 87% /
# 0.62s). Parakeet is opt-in until the real-voice eval confirms and the
# noise gates are recalibrated: it emits NO avg_logprob /
# compression_ratio / no_speech_prob, so every conf-based media-noise
# gate downstream fails open under it.
ENGINE_DEFAULT = os.environ.get("STT_ENGINE", "whisper")
PARAKEET_DIR = os.environ.get(
    "STT_PARAKEET_DIR",
    os.path.join(REPO_ROOT, "models", "stt",
                 "sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-int8"))
AGENTS_DIR = os.environ.get(
    "IGNIS_AGENTS_DIR", os.path.join(REPO_ROOT, ".voice", "agents"))
PROJECTS_FILE = os.path.expanduser("~/.config/voicemode/projects")

# Vocabulary Whisper mangles without context — the words spoken at the
# voice pipeline daily. Dynamic parts (active task codenames, project
# names) are appended per request. Kept short: faster-whisper caps
# hotwords at half the prompt window, and a bloated list dilutes the
# bias toward the words that matter.
STATIC_HOTWORDS = [
    "claude", "opencode", "Ignis", "tts-amd", "Orpheus", "Whisper",
    "ollama", "GLM", "Qwen", "voicemode", "distrobox", "worktree",
]


def build_hotwords(extra: str = "") -> str:
    """Assemble the hotword list: static vocab + active job codenames +
    known project names. Fails open — any I/O problem just means fewer
    hotwords, never a failed transcription."""
    words = list(STATIC_HOTWORDS)
    seen = {w.lower() for w in words}

    def add(w):
        w = (w or "").strip()
        if w and w.lower() not in seen:
            seen.add(w.lower())
            words.append(w)

    now = time.time()
    jobs_dir = os.path.join(AGENTS_DIR, "jobs")
    try:
        for f in sorted(os.listdir(jobs_dir)):
            if not f.endswith(".json"):
                continue
            try:
                with open(os.path.join(jobs_dir, f)) as fh:
                    j = json.load(fh)
            except (OSError, ValueError):
                continue
            # Same 48h window assign_name() uses to recycle codenames.
            if now - j.get("updated", 0) < 48 * 3600:
                add(j.get("name"))
                add(j.get("project"))
    except OSError:
        pass
    reg_dir = os.path.join(AGENTS_DIR, "registry")
    try:
        for f in sorted(os.listdir(reg_dir)):
            if not f.endswith(".json"):
                continue
            try:
                with open(os.path.join(reg_dir, f)) as fh:
                    d = json.load(fh).get("dir", "")
            except (OSError, ValueError):
                continue
            if d:
                add(os.path.basename(d.rstrip("/")))
    except OSError:
        pass
    try:
        with open(PROJECTS_FILE) as fh:
            for line in fh:
                line = line.strip()
                if line and "\t" in line and not line.startswith("#"):
                    add(line.split("\t", 1)[0])
    except OSError:
        pass
    for w in (extra or "").split(","):
        add(w)
    return ", ".join(words[:40])


# Mishears too phonetically distant for fix_vocab's character-level
# fuzzy match ("Occam" vs "open" shares almost nothing). Keys are spoken
# forms, values must be hotwords — an alias only fires when its target
# is in the request's live vocabulary. Grown from observed mishears
# (stt-mine surfaces candidates); per-box additions go in
# .voice/stt-aliases.json with the same shape.
STATIC_ALIASES = {
    "occam code": "opencode",
}
ALIASES_FILE = os.path.join(REPO_ROOT, ".voice", "stt-aliases.json")


def fix_vocab(text: str, hotwords: str):
    """Post-ASR vocabulary correction: map mangled forms of the hotword
    vocabulary back to their canonical spelling ("Occam code" ->
    "opencode", "work tree" -> "worktree"). Whisper gets these right via
    decode-time hotword biasing; Parakeet/NeMo decoding has no working
    equivalent (modified_beam_search hotwords tested 2026-07-25: zero
    recall gain), so the bias runs on the transcript instead.

    Conservative by design: a window of 1-3 words is replaced only when
    its squashed form is a close fuzzy match for a hotword (or an exact
    match for a known alias of one), so plain speech passes through
    untouched. Returns (corrected_text, n_fixes).
    """
    from difflib import SequenceMatcher

    def squash(s):
        return "".join(c for c in s.lower() if c.isalnum())

    terms = []
    for t in (hotwords or "").split(","):
        t = t.strip()
        sq = squash(t)
        if len(sq) >= 4:
            terms.append((t, sq))
    if not terms or not text:
        return text, 0

    term_sq = {sq: surface for surface, sq in terms}
    aliases = dict(STATIC_ALIASES)
    try:
        with open(ALIASES_FILE) as f:
            aliases.update(json.load(f))
    except (OSError, ValueError):
        pass
    amap = {}
    for spoken, canon in aliases.items():
        csq = squash(canon)
        if csq in term_sq:
            amap[squash(spoken)] = term_sq[csq]

    def ratio(a, b):
        return SequenceMatcher(None, a, b).ratio() if a else 0.0

    words = text.split()
    out, fixes, i = [], 0, 0
    while i < len(words):
        best = None  # (ratio, span, surface); ties prefer smaller span
        for span in (1, 2, 3):
            if i + span > len(words):
                break
            sq = squash("".join(words[i:i + span]))
            if len(sq) < 4:
                continue
            if sq in amap:
                best = (1.0, span, amap[sq])
                break
            for surface, tsq in terms:
                # Squashed-form similarity; short vocab needs a near
                # match, longer words can absorb more damage.
                thr = 0.74 if len(tsq) < 6 else 0.70
                r = 1.0 if sq == tsq else ratio(sq, tsq)
                if r < thr:
                    continue
                if span > 1:
                    # Both edge words must earn their place — otherwise
                    # a window that merely CONTAINS the term swallows
                    # its neighbours ("the opencode" -> "opencode").
                    r_wo_first = ratio(
                        squash("".join(words[i + 1:i + span])), tsq)
                    r_wo_last = ratio(
                        squash("".join(words[i:i + span - 1])), tsq)
                    if r <= max(r_wo_first, r_wo_last):
                        continue
                if best is None or (r, -span) > (best[0], -best[1]):
                    best = (r, span, surface)
        if best:
            _, span, surface = best
            # Preserve trailing punctuation of the window's last word.
            tail = ""
            for c in reversed(words[i + span - 1]):
                if c.isalnum():
                    break
                tail = c + tail
            repl = surface + tail
            if " ".join(words[i:i + span]) != repl:
                fixes += 1
            out.append(repl)
            i += span
        else:
            out.append(words[i])
            i += 1
    return " ".join(out), fixes


class SttDaemon:
    def __init__(self, socket_path: str, model_name: str,
                 engine: str = ENGINE_DEFAULT):
        self.socket_path = socket_path
        self.model_name = model_name
        self.engine = engine
        self.model = None
        self.running = False
        self.server_sock = None

    def _claim_socket(self):
        """Bind the socket BEFORE the slow model load, so the path is
        claimed atomically and concurrent starters exit instead of
        stacking. Never unlink a path another daemon may be serving or
        loading behind — only a truly dead one (connection refused)."""
        for attempt in (1, 2):
            try:
                self.server_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                self.server_sock.bind(self.socket_path)
                return
            except OSError:
                self.server_sock.close()
                self.server_sock = None
                probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    probe.settimeout(1.0)
                    probe.connect(self.socket_path)
                    # Someone is listening (serving or still loading).
                    print(f"Daemon already running/starting on {self.socket_path}",
                          file=sys.stderr)
                    sys.exit(1)
                except OSError:
                    # Dead socket file — safe to take over.
                    if attempt == 2:
                        raise
                    try:
                        os.unlink(self.socket_path)
                    except OSError:
                        pass
                finally:
                    probe.close()

    def start(self):
        self._claim_socket()
        os.chmod(self.socket_path, 0o777)
        self._rotate_history()
        self._probe_voice_writable()
        # Listen right away: pings during the load connect but get no
        # reply (False), so the wrapper keeps waiting instead of spawning.
        self.server_sock.listen(4)

        t0 = time.time()
        if self.engine == "parakeet":
            import sherpa_onnx
            print(f"Loading parakeet model '{os.path.basename(PARAKEET_DIR)}'"
                  " (CPU int8)...", end=" ", flush=True)
            self.model = sherpa_onnx.OfflineRecognizer.from_transducer(
                encoder=os.path.join(PARAKEET_DIR, "encoder.int8.onnx"),
                decoder=os.path.join(PARAKEET_DIR, "decoder.int8.onnx"),
                joiner=os.path.join(PARAKEET_DIR, "joiner.int8.onnx"),
                tokens=os.path.join(PARAKEET_DIR, "tokens.txt"),
                model_type="nemo_transducer",
                num_threads=4,
            )
        else:
            from faster_whisper import WhisperModel
            print(f"Loading faster-whisper model '{self.model_name}' (CPU int8)...", end=" ", flush=True)
            self.model = WhisperModel(self.model_name, device="cpu", compute_type="int8")
        print(f"✓ ({time.time() - t0:.1f}s)")

        self.server_sock.settimeout(1.0)
        self.running = True

        def _shutdown(signum, frame):
            print(f"\nShutting down (signal {signum})...", file=sys.stderr)
            self.running = False

        signal.signal(signal.SIGTERM, _shutdown)
        signal.signal(signal.SIGINT, _shutdown)

        print(f"STT daemon listening on {self.socket_path}", file=sys.stderr)
        try:
            while self.running:
                try:
                    conn, _ = self.server_sock.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                self._handle_client(conn)
        finally:
            self._cleanup()

    def _cleanup(self):
        try:
            if self.server_sock:
                self.server_sock.close()
        except OSError:
            pass
        if os.path.exists(self.socket_path):
            try:
                os.unlink(self.socket_path)
            except OSError:
                pass
        print("Daemon stopped.", file=sys.stderr)

    def _handle_client(self, conn):
        # A dead/half-open client must not wedge the single-threaded
        # accept loop — cap how long we wait for it to speak.
        conn.settimeout(30.0)
        try:
            while self.running:
                msg = sock_recv_json(conn)
                if msg is None:
                    break
                cmd = msg.get("cmd")
                if cmd == "ping":
                    sock_send_json(conn, {"type": "pong", "status": "ok"})
                elif cmd == "transcribe":
                    self._handle_transcribe(conn, msg)
                else:
                    sock_send_json(conn, {"type": "error", "msg": f"Unknown command: {cmd}"})
        except (ConnectionError, BrokenPipeError, OSError):
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _handle_transcribe(self, conn, msg):
        path = msg.get("path", "")
        language = msg.get("language", "en")
        if not os.path.isfile(path):
            sock_send_json(conn, {"type": "error", "msg": f"No such file: {path}"})
            return
        try:
            hotwords = build_hotwords(msg.get("hotwords", ""))
        except Exception:
            hotwords = ""
        # Callers whose audio is ALREADY speech-bounded (the hands-free
        # listener VAD-gates segments with a 512ms preroll) send
        # {"vad": false}: whisper's internal VAD re-trimming those edges
        # was eating soft first syllables ("misses the start of what I
        # say", 2026-07-18). Raw files (CLI, listen) keep the filter.
        use_vad = bool(msg.get("vad", True))
        try:
            t0 = time.time()
            tok_conf = None
            if self.engine == "parakeet":
                # No VAD pass here: the transducer decodes silence to
                # nothing on its own, and handsfree segments arrive
                # pre-VAD'd anyway.
                text, duration, tok_conf = self._decode_parakeet(path)
                conf = comp = no_speech = None
            else:
                segments, info = self.model.transcribe(
                    path,
                    language=language,
                    beam_size=5,
                    vad_filter=use_vad,
                    vad_parameters={"min_silence_duration_ms": 300},
                    hotwords=hotwords or None,
                )
                segs = list(segments)
                text = " ".join(s.text.strip() for s in segs).strip()
                duration = info.duration
                # Duration-weighted confidence — downstream (ignis-ctl) skips
                # the clarifier when this is high and the text has no vague
                # references to resolve.
                wsum = sum(s.end - s.start for s in segs)
                conf = (sum(s.avg_logprob * (s.end - s.start) for s in segs)
                        / wsum) if wsum else None
                # Whisper's own hallucination signals, previously discarded:
                # degenerate repetition ("ehehehe..." at avg_logprob -0.05)
                # shows up as a huge compression_ratio, and text decoded from
                # non-speech carries a high no_speech_prob — both catch what
                # every avg_logprob threshold misses. Worst segment wins.
                # Captured for history/callers now; gate thresholds get
                # calibrated once real data accumulates.
                comp = max((s.compression_ratio for s in segs), default=None)
                no_speech = max((s.no_speech_prob for s in segs), default=None)
            # Canonical-vocab correction on the final transcript — for
            # whisper this catches what hotword biasing still misses
            # (synthetic eval: recall 87%->93%), for parakeet it IS the
            # biasing mechanism. IGNIS_STT_FIX=0 disables.
            fixes = 0
            if os.environ.get("IGNIS_STT_FIX", "1") != "0":
                text, fixes = fix_vocab(text, hotwords)
            elapsed = time.time() - t0
            resp = {
                "type": "done",
                "text": text,
                "engine": self.engine,
                "vocab_fixes": fixes,
                "duration": round(duration, 2),
                "elapsed": round(elapsed, 2),
                "hotwords": hotwords,
            }
            if conf is not None:
                resp["avg_logprob"] = round(conf, 3)
            if comp is not None:
                resp["compression_ratio"] = round(comp, 3)
            if no_speech is not None:
                resp["no_speech_prob"] = round(no_speech, 3)
            if tok_conf is not None:
                # Parakeet's per-token log-probs, a DIFFERENT scale than
                # whisper's avg_logprob — captured for gate calibration,
                # never fed to the existing conf thresholds.
                resp["avg_token_logprob"] = round(tok_conf, 3)
            self._save_last(text, conf, comp, no_speech)
            self._append_history({
                "ts": round(time.time(), 2),
                "text": text,
                "engine": self.engine,
                "vocab_fixes": fixes,
                "avg_logprob": None if conf is None else round(conf, 3),
                "compression_ratio": None if comp is None else round(comp, 3),
                "no_speech_prob": (None if no_speech is None
                                   else round(no_speech, 3)),
                "avg_token_logprob": (None if tok_conf is None
                                      else round(tok_conf, 3)),
                "duration": round(duration, 2),
                "elapsed": round(elapsed, 2),
                "source": str(msg.get("source", ""))[:24],
            })
            sock_send_json(conn, resp)
        except Exception as e:
            sock_send_json(conn, {"type": "error", "msg": str(e)})

    def _decode_parakeet(self, path):
        """Returns (text, audio_duration_s, mean_token_logprob)."""
        import soundfile as sf
        samples, sr = sf.read(path, dtype="float32", always_2d=True)
        mono = samples.mean(axis=1)
        stream = self.model.create_stream()
        stream.accept_waveform(sr, mono)  # resamples to 16k internally
        self.model.decode_stream(stream)
        r = stream.result
        ys = list(getattr(r, "ys_log_probs", None) or [])
        tok_conf = (sum(ys) / len(ys)) if ys else None
        return r.text.strip(), len(mono) / float(sr), tok_conf

    # Set by _probe_voice_writable(); stays False when .voice can't take
    # new dentries, and _save_last then no-ops for the daemon's lifetime.
    VOICE_WRITABLE = False

    @classmethod
    def _probe_voice_writable(cls):
        """2026-07-20: concurrent unlink/glob in .voice from two racing
        daemon starts wedged the DIRECTORY itself in ntfs3 D-state —
        after that, ANY file create in .voice hangs unkillably. A hung
        _save_last would take the whole serve loop with it, so probe
        once from a throwaway thread: if the create doesn't finish in
        5s, sacrifice the thread (it's already unkillable) and serve
        without stt-last updates. Heals itself on the post-reboot start.
        Do NOT add glob/unlink sweeps of .voice here — that's what
        caused the wedge."""
        import threading

        def probe():
            p = os.path.join(REPO_ROOT, ".voice",
                             ".probe.%d.tmp" % os.getpid())
            try:
                with open(p, "x"):
                    pass
                os.unlink(p)
                cls.VOICE_WRITABLE = True
            except OSError:
                pass

        t = threading.Thread(target=probe, daemon=True)
        t.start()
        t.join(5)
        if not cls.VOICE_WRITABLE:
            print(".voice not writable (ntfs3 wedge?) — "
                  "stt-last.json updates disabled", file=sys.stderr)

    @classmethod
    def _save_last(cls, text, conf, comp=None, no_speech=None):
        """Side-channel for callers that only see the transcript text
        (listen -> ignis --handle passes a bare string)."""
        if not text or conf is None or not cls.VOICE_WRITABLE:
            return
        try:
            # tmp+replace, never open("w"): concurrent O_TRUNC on this
            # ntfs3 disk wedges the inode in unkillable D-state (struck
            # twice, 2026-07-17 and -18 — the second time five racing
            # daemons all truncating shared files froze the STT stack).
            path = os.path.join(REPO_ROOT, ".voice", "stt-last.json")
            tmp = "%s.%d.tmp" % (path, os.getpid())
            try:
                with open(tmp, "x") as f:
                    d = {"text": text, "avg_logprob": round(conf, 3),
                         "ts": time.time()}
                    if comp is not None:
                        d["compression_ratio"] = round(comp, 3)
                    if no_speech is not None:
                        d["no_speech_prob"] = round(no_speech, 3)
                    json.dump(d, f)
                os.replace(tmp, path)
            except OSError:
                # One transient os.replace failure used to strand the tmp,
                # and every later open("x") then hit FileExistsError — the
                # daemon silently stopped updating stt-last.json for the
                # rest of its life (struck 2026-07-20, orphans from three
                # separate days on disk; ignis-ctl gated on stale conf).
                # Unlink so the next transcription starts clean.
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
        except OSError:
            pass

    HISTORY = os.path.join(REPO_ROOT, ".voice", "stt-history.jsonl")

    @classmethod
    def _rotate_history(cls):
        """Once per daemon start: rename (never truncate — ntfs3) the
        history when it outgrows ~5MB, keeping one previous generation."""
        try:
            if os.path.getsize(cls.HISTORY) > 5_000_000:
                os.replace(cls.HISTORY, cls.HISTORY + ".1")
        except OSError:
            pass

    @classmethod
    def _append_history(cls, entry):
        """Every transcription, append-only. This is the corpus the
        mishear/false-wake mining runs on — stt-last.json only ever
        holds the final utterance."""
        try:
            with open(cls.HISTORY, "a") as f:
                f.write(json.dumps(entry) + "\n")
        except OSError:
            pass


def autostart_daemon(socket_path: str, model_name: str, timeout: float = 120) -> bool:
    if ping(socket_path):
        return True
    cmd = [
        sys.executable, os.path.abspath(__file__), "serve",
        "--socket", socket_path,
        "--model", model_name,
    ]
    log_path = os.path.join(os.path.dirname(socket_path), ".stt-daemon.log")
    with open(log_path, "ab") as log:
        subprocess.Popen(cmd, stdout=log, stderr=log, start_new_session=True)
    print("Starting STT daemon...", end=" ", flush=True, file=sys.stderr)
    t0 = time.time()
    while time.time() - t0 < timeout:
        time.sleep(0.5)
        if ping(socket_path):
            print("ready.", file=sys.stderr)
            return True
    print("timed out.", file=sys.stderr)
    return False


def transcribe_via_daemon(socket_path: str, path: str, language: str = "en",
                          hotwords: str = "", source: str = "") -> dict:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(300)
    sock.connect(socket_path)
    try:
        sock_send_json(sock, {"cmd": "transcribe", "path": os.path.abspath(path),
                              "language": language, "hotwords": hotwords,
                              "source": source})
        resp = sock_recv_json(sock)
        return resp or {"type": "error", "msg": "connection closed"}
    finally:
        sock.close()


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "serve":
        parser = argparse.ArgumentParser(prog="transcribe.py serve")
        parser.add_argument("--socket", default=SOCKET_DEFAULT)
        parser.add_argument("--model", default=MODEL_DEFAULT)
        parser.add_argument("--engine", default=ENGINE_DEFAULT,
                            choices=("whisper", "parakeet"))
        args = parser.parse_args(sys.argv[2:])
        SttDaemon(args.socket, args.model, args.engine).start()
        return

    parser = argparse.ArgumentParser(description="Transcribe a WAV file (auto-starts STT daemon)")
    parser.add_argument("path", help="Audio file to transcribe")
    parser.add_argument("--socket", default=SOCKET_DEFAULT)
    parser.add_argument("--model", default=MODEL_DEFAULT)
    parser.add_argument("--language", default="en")
    parser.add_argument("--json", action="store_true", help="Print full JSON response")
    parser.add_argument("--hotwords", default="",
                        help="Extra comma-separated hotwords for this request")
    parser.add_argument("--source", default="",
                        help="History tag: 'cli' for real dictation (mined); "
                             "empty means test/eval replay (excluded)")
    args = parser.parse_args()

    if not autostart_daemon(args.socket, args.model):
        sys.exit(1)
    resp = transcribe_via_daemon(args.socket, args.path, args.language,
                                 args.hotwords, args.source)
    if resp.get("type") == "error":
        print(f"ERROR: {resp.get('msg')}", file=sys.stderr)
        sys.exit(1)
    if args.json:
        import json
        print(json.dumps(resp))
    else:
        print(resp.get("text", ""))


if __name__ == "__main__":
    main()
