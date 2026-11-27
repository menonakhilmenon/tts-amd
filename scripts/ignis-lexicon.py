#!/usr/bin/env python3
"""Maintain orpheus/lexicon.toml, the pronunciation dictionary (how Ignis SAYS
words, per voice and per context).

    ignis-lexicon.py list                       # every entry, its voices and context
    ignis-lexicon.py show "text" [--voice V]    # what each voice is told to say
    ignis-lexicon.py ab WORD CAND [CAND...]     # ear-test spellings on the live voice
        [--carrier "Shall I ask {} now?"]...    #   your own sentences ({} = the word)
        [--repeat 3] [--play]                   #   renders per carrier; play one of each
    ignis-lexicon.py add WORD SAY [--voice V]... [--before RE] [--after RE]
        [--case] --why "evidence"

`ab` renders each candidate (and WORD itself, the baseline) on whichever
voice daemon is live on orpheus/.snac.sock, unnormalised, and has the speak
eval's judge (faster-whisper small.en) transcribe it: a candidate scores when
the judge hears WORD. It prints the `add` command for the winner; nothing is
written until you run it. `add` puts a voice- or context-specific entry above
the general entry for the same word, since entries apply top to bottom.

`ab` and `show --voice` need .venv (the judge); list/show/add are stdlib.
"""

import argparse
import importlib.util
import os
import re
import subprocess
import sys
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "orpheus"))
import pronounce  # noqa: E402

VOICES = ("orpheus", "pocket", "qwen3tts")
CARRIERS = ["{} is ready, sir.",
            "Shall I ask {} to look into it?",
            "I've checked {}, and everything appears to be in order."]


def cmd_list(_args):
    for e in pronounce.load_lexicon(pronounce.LEXICON_PATH):
        d = e.d
        what = d.get("word") or "/%s/" % d["pattern"]
        ctx = " ".join(x for x in (
            "before=/%s/" % d["before"] if d.get("before") else "",
            "after=/%s/" % d["after"] if d.get("after") else "",
            "case" if d.get("case") else "") if x)
        print("%-22s -> %-14s %-18s %s" % (
            what, d["say"], ",".join(d.get("voices") or ["all"]), ctx))


def cmd_show(args):
    text = " ".join(args.text)
    for v in ([args.voice] if args.voice else VOICES):
        print("%-9s %s" % (v, pronounce.normalize(text, v)))


def _speak_eval():
    spec = importlib.util.spec_from_file_location(
        "se", os.path.join(REPO, "scripts", "ignis-speak-eval.py"))
    se = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(se)
    return se


def _live_engine(se):
    import socket
    from ipc import sock_recv_json, sock_send_json
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(3)
    try:
        s.connect(se.SNAC_SOCK)
        sock_send_json(s, {"cmd": "ping"})
        return (sock_recv_json(s) or {}).get("engine", "orpheus")
    except OSError:
        return None
    finally:
        s.close()


def cmd_ab(args):
    se = _speak_eval()
    engine = _live_engine(se)
    if not engine:
        sys.exit("no voice daemon on %s: open the page or run ./speak once" % se.SNAC_SOCK)
    carriers = args.carrier or CARRIERS
    for c in carriers:
        if "{}" not in c:
            sys.exit("carrier needs a {} where the word goes: %r" % c)
    target = set(se.canon(args.word))   # canon() returns a token list
    print("voice: %s  (%d carriers x %d renders; judge hears %r?)"
          % (engine, len(carriers), args.repeat, args.word), flush=True)
    results = []
    for cand in [args.word] + [c for c in args.cand if c != args.word]:
        hits = n = 0
        heard = []
        sample = None
        for c in carriers:
            ref = se.canon(se.spoken_reference(c.format(args.word)))
            for _ in range(args.repeat):
                pcm, _, _, _ = se.render(c.format(cand), raw=True)
                if sample is None:
                    sample = pcm
                hyp = se.judge(pcm)
                r, h = se.reconcile(ref, se.canon(hyp))
                _, bad = se.align(r, h)
                miss = [hh for rr, hh in bad if rr in target]
                n += 1
                hits += not miss
                if miss:
                    heard.append(miss[0] or "_")
        results.append((hits, cand))
        print("  %-18s %d/%d  %s" % (cand, hits, n,
                                     ("misheard: " + ", ".join(heard)) if heard else ""),
              flush=True)
        if args.play and sample is not None and len(sample):
            _play(sample)
    base = results[0][0]
    best_hits, best = max(results[1:] or results, key=lambda r: r[0])
    n = len(carriers) * args.repeat
    print()
    if best == args.word or best_hits <= base:
        print("No candidate beats %r as written (%d/%d): add nothing." % (args.word, base, n))
        return
    tried = "; ".join("'%s' %d/%d" % (c, h, n) for h, c in results)
    why = "%s: raw %s (%s)" % (engine, tried, __import__("time").strftime("%Y-%m-%d"))
    print("Best: %r %d/%d vs %d/%d as written. To use it for this voice:" % (best, best_hits, n, base, n))
    print("  scripts/ignis-lexicon.py add %s %s --voice %s --why %s" % (
        _q(args.word), _q(best), engine, _q(why)))


def _q(s):
    return "'" + s.replace("'", "'\\''") + "'"


def _play(pcm):
    import numpy as np
    import soundfile as sf
    with tempfile.NamedTemporaryFile(suffix=".wav", dir="/dev/shm") as f:
        sf.write(f.name, np.asarray(pcm, dtype=np.int16), 24000)
        subprocess.run(["paplay", f.name], check=False)


def _toml_str(s):
    # TOML literal strings cannot hold a single quote; fall back to basic.
    if "'" not in s and "\n" not in s:
        return "'%s'" % s
    return '"%s"' % s.replace("\\", "\\\\").replace('"', '\\"')


def cmd_add(args):
    entry = {"word": args.word, "say": args.say}
    if args.case:
        entry["case"] = True
    if args.voice:
        bad = [v for v in args.voice if v not in VOICES]
        if bad:
            sys.exit("unknown voice %s (voices: %s)" % (bad, ", ".join(VOICES)))
        entry["voices"] = args.voice
    if args.before:
        entry["before"] = args.before
    if args.after:
        entry["after"] = args.after
    entry["why"] = args.why
    pronounce.Entry(entry)            # validates the regexes before writing
    block = "[[entry]]\n" + "".join(
        "%s = %s\n" % (k, "[%s]" % ", ".join('"%s"' % x for x in v)
                       if isinstance(v, list) else "true" if v is True
                       else _toml_str(v))
        for k, v in entry.items())

    path = pronounce.LEXICON_PATH
    text = open(path).read()
    specific = bool(args.voice or args.before or args.after)
    # Above the first general entry that would rewrite this word first.
    at = len(text)
    if specific:
        for m in re.finditer(r"(?m)^\[\[entry\]\]\n", text):
            nxt = text.find("\n[[entry]]", m.end())
            body = text[m.end(): nxt if nxt >= 0 else len(text)]
            e = pronounce.load_lexicon_text("[[entry]]\n" + body)[0]
            if not e.voices and not e.d.get("before") and not e.d.get("after") \
                    and e.rx.search(args.word):
                at = m.start()
                break
    if at == len(text):
        new = text.rstrip("\n") + "\n\n" + block
    else:
        new = text[:at] + block + "\n" + text[at:]
    pronounce.load_lexicon_text(new)  # whole file must still parse
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(new)
    os.replace(tmp, path)
    print("added to %s%s:\n%s" % (os.path.relpath(path, REPO),
                                  " (above the general entry)" if at < len(text) else "",
                                  block))
    cmd_show(argparse.Namespace(text=[args.word], voice=None))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    s = sub.add_parser("show")
    s.add_argument("text", nargs="+")
    s.add_argument("--voice", choices=VOICES)
    a = sub.add_parser("ab")
    a.add_argument("word")
    a.add_argument("cand", nargs="+")
    a.add_argument("--carrier", action="append")
    a.add_argument("--repeat", type=int, default=3)
    a.add_argument("--play", action="store_true")
    d = sub.add_parser("add")
    d.add_argument("word")
    d.add_argument("say")
    d.add_argument("--voice", action="append", choices=VOICES)
    d.add_argument("--before")
    d.add_argument("--after")
    d.add_argument("--case", action="store_true")
    d.add_argument("--why", required=True)
    args = ap.parse_args()
    {"list": cmd_list, "show": cmd_show, "ab": cmd_ab, "add": cmd_add}[args.cmd](args)


if __name__ == "__main__":
    main()
