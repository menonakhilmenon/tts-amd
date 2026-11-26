#!/usr/bin/env python3
"""Run the REAL `ignis-ctl.py handle()` over a conversation, executing nothing.

The listen-side eval (`scripts/ignis-listen-eval.py`) owns the audio: it
synthesises each turn, transcribes it the way the STT daemon does, and hands
the transcripts here. This file owns the brain: every turn goes through the
same handle() a spoken command takes — noise gates, the clarifier and its
pending-question merge, route(), bind() — and stops at the one edge that would
touch the machine.

Why handle() and not `ignis-ctl.py plan`: `plan` is route+bind only. Every
delegation failure akhil hit on 2026-11-26 happened in the CLARIFIER, before
route() ran ("It's not crann model, it's Qwen model" was rewritten into
"replace the CRAN model with the Qwen model in tts-amd" and dispatched a new
task). A test that skips clarify() cannot see the bug class that is actually
biting.

What is stubbed, and nothing else:
  perform() for kind == "op"   records {op, args}; the op never executes
  do_chat()                    records "chat"; composing prose is not under test
  speak / speak_bg / speak_stream   silent
  log()                        captured per turn (the clarifier's rewrite lives
                               there), never written to .voice/ignis.log
  emit_verdict()               captured (noise verdicts)

Everything mutable lives under $IGNIS_AGENTS_DIR / $IGNIS_REGISTRY_ROOT, which
the caller MUST point at a throwaway directory — this refuses to run against
the live .voice/agents. Context, focus and clarify-pending are real files in
that sandbox, so turn N+1 sees what turn N left behind exactly as it would
live.

Protocol: one JSON object on stdin, {"turns": [{"text", "conf", "comp",
"nos"}, ...]}; one JSON object on stdout, {"turns": [result, ...]}.
"""

import importlib.util
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
LIVE = os.path.realpath(os.path.join(REPO, ".voice", "agents"))


def _refuse_live():
    for var in ("IGNIS_AGENTS_DIR", "IGNIS_REGISTRY_ROOT"):
        v = os.environ.get(var)
        if not v:
            sys.exit("ignis_eval_driver: %s must be set to a sandbox" % var)
        if os.path.realpath(v) == LIVE:
            sys.exit("ignis_eval_driver: %s points at the live state" % var)


def load_ctl():
    sys.path.insert(0, HERE)
    spec = importlib.util.spec_from_file_location(
        "ignis_ctl", os.path.join(HERE, "ignis-ctl.py"))
    ctl = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ctl)
    return ctl


def main():
    _refuse_live()
    req = json.load(sys.stdin)
    ctl = load_ctl()

    cur = {}
    real_perform = ctl.perform

    def perform(plan, caller="voice", original=None, reflex=None):
        kind = plan.get("kind")
        if kind == "op":
            cur["stage"] = "op"
            cur["op"] = plan.get("op")
            cur["args"] = plan.get("args")
            return "[would run %s %s]" % (plan.get("op"),
                                          json.dumps(plan.get("args")))
        if kind == "chat":
            cur["stage"] = "chat"
            return "[chat]"
        cur["stage"] = kind
        if kind == "refuse":
            cur["refusal"] = plan.get("code")
        return real_perform(plan, caller=caller, original=original,
                            reflex=reflex)

    def log(msg):
        cur.setdefault("log", []).append(str(msg))

    def verdict(kind, detail=""):
        cur["verdict"] = kind
        cur["verdict_detail"] = detail

    def silent(*a, **k):
        return None

    def speak_stream(token_iter, *a, **k):
        return "".join(t for t in token_iter if isinstance(t, str))

    ctl.perform = perform
    ctl.log = log
    ctl.emit_verdict = verdict
    ctl.speak = silent
    ctl.speak_bg = silent
    ctl.speak_stream = speak_stream
    ctl.do_chat = lambda *a, **k: "[chat]"

    out = []
    for t in req["turns"]:
        cur.clear()
        for env, key in (("IGNIS_STT_CONF", "conf"),
                         ("IGNIS_STT_COMP", "comp"),
                         ("IGNIS_STT_NO_SPEECH", "nos")):
            v = t.get(key)
            if v is None:
                os.environ.pop(env, None)
            else:
                os.environ[env] = str(v)
        # A conf of None with no env set would fall back to the LIVE
        # .voice/stt-last.json side-channel; a sentinel that can never match
        # keeps text-mode turns from borrowing a real utterance's score.
        ctl.STT_LAST = os.path.join(os.environ["IGNIS_AGENTS_DIR"],
                                    "no-stt-last.json")
        # handle() prints its reply (stdout is what ignis-web speaks); ours
        # carries the JSON result, so its prints go to stderr.
        real_stdout, sys.stdout = sys.stdout, sys.stderr
        t0 = time.time()
        try:
            reply = ctl.handle(t["text"], do_speak=False)
        except Exception as e:  # a crash is a finding, not a harness error
            cur["stage"] = "crash"
            cur["error"] = "%s: %s" % (type(e).__name__, e)
            reply = ""
        finally:
            sys.stdout = real_stdout
        res = dict(cur)
        # Thinking time: gates + clarify + route + bind. Chat composition is
        # stubbed, so a chat turn's time excludes the reply itself.
        res["ms"] = int((time.time() - t0) * 1000)
        res["reply"] = reply
        if "stage" not in res:
            # handle() returned before perform(): a noise gate or a clarify
            # question.
            res["stage"] = "noise" if res.get("verdict") == "noise" else (
                "ask" if reply else "silent")
        res["clarified"] = next(
            (ln for ln in res.get("log", []) if ln.startswith("clarified ")),
            None)
        out.append(res)
    json.dump({"turns": out}, sys.stdout)


if __name__ == "__main__":
    main()
