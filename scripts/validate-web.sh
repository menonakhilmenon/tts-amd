#!/usr/bin/env bash
# Automated validation of the Ignis browser front-end (scripts/ignis-web.py).
#
#   scripts/validate-web.sh            full suite (real speech: barge-in, TTL)
#   scripts/validate-web.sh --quick    skip everything that needs the SNAC daemon
#
# Companion to scripts/validate-ignis.sh, which covers the controller this
# server shells out to and which must keep passing unchanged. This suite
# covers what the browser migration added: the WebSocket transport, the
# presence gate, the Host/Origin/token checks, push-to-talk gating, barge-in
# and the speech queue that replaced agentspeak's flock.
#
# The assertions themselves live in scripts/web-eval.py — a headless
# WebSocket client that drives a REAL server (AGENTS.md § Tests: a
# browser in CI is not viable). This script owns the fixture: it starts its
# own sandboxed server, feeds web-eval.py's RESULT lines through the house
# ok/bad reporters, adds the shell-level checks (the _speak_raw web sink,
# agentspeak's silence, the segmenter constants) and guarantees the teardown.
#
# Safety, because this runs on a live machine:
#   * The controller is STUBBED by default (a python3 shim on PATH that
#     intercepts `ignis-ctl.py handle`). ignis-ctl really dispatches coding
#     agents and really elevates permissions; validate-ignis.sh is where it
#     gets exercised. Set IGNIS_WEB_EVAL_REAL_CTL=1 to run the real one —
#     web-eval.py still only ever replays read-only sentences.
#   * All mutable controller state goes to a throwaway IGNIS_AGENTS_DIR, and
#     IGNIS_NO_SPEAK=1, exactly as validate-ignis.sh does.
#   * Port 8787 must be FREE. If something is already on it we abort rather
#     than kill it — that could be the user's real session.
#   * Scratch lives in /dev/shm, never under .voice/ (the repo disk is ntfs3;
#     concurrent churn there wedged this pipeline in D-state on 2026-07-17).
set -uo pipefail

REPO_DIR="/home/akhil/tts-amd"
VENV_PY="${REPO_DIR}/.venv/bin/python"
WEB_EVAL="${REPO_DIR}/scripts/web-eval.py"
SERVER="${REPO_DIR}/scripts/ignis-web.py"
PORT="${IGNIS_WEB_PORT:-8787}"
SNAC_SOCK="${REPO_DIR}/orpheus/.snac.sock"
ENABLED_FLAG="${HOME}/.config/voicemode/enabled"
TOKEN_FILE="${HOME}/.config/voicemode/web-token"
SPEAK_LOG="${REPO_DIR}/.voice/agentspeak.log"
QUICK=0
[ "${1:-}" = "--quick" ] && QUICK=1

# Test the voice the live server uses. The sandbox server is started by hand,
# not by the unit, so without this it would default to orpheus and replace a
# live qwen3tts/pocket daemon on the shared socket (2026-11-27: a run quietly
# swapped Pocket back to Orpheus).
if [ -z "${IGNIS_TTS_ENGINE:-}" ]; then
    IGNIS_TTS_ENGINE=$(systemctl --user show ignis-web -p Environment --value 2>/dev/null \
        | tr ' ' '\n' | sed -n 's/^IGNIS_TTS_ENGINE=//p' | tail -1)
    export IGNIS_TTS_ENGINE="${IGNIS_TTS_ENGINE:-pocket}"
fi

PASS=0; FAIL=0
ok()   { PASS=$((PASS+1)); printf '  \033[32mPASS\033[0m %s\n' "$1"; }
bad()  { FAIL=$((FAIL+1)); printf '  \033[31mFAIL\033[0m %s — %s\n' "$1" "$2"; }
say()  { printf '\033[1m== %s\033[0m\n' "$1"; }
note() { printf '       \033[2m%s\033[0m\n' "$1"; }

port_busy() { ss -ltnH 2>/dev/null | awk '{print $4}' | grep -q ":${PORT}\$"; }

# The presence flag is server-owned and the server clears it on shutdown, so
# remember what the user had and put it back.
FLAG_WAS=0
[ -f "$ENABLED_FLAG" ] && FLAG_WAS=1

# The suite's sentences are transcribed for real, so it starts the shared STT
# daemon if none is up — with this sandbox's environment (IGNIS_WEB_LOG in
# /dev/shm, IGNIS_NO_SPEAK=1), where it then outlived the run and kept a CPU
# model resident while the real service was stopped (seen 2026-11-26). Stop
# it again if, and only if, this run started it.
stt_pids() { python3 "${REPO_DIR}/scripts/stt-daemon-pids.py"; }
STT_WAS="$(stt_pids)"

SANDBOX=""
SRV_PID=""
cleanup() {
    local rc=$?
    if [ -n "$SRV_PID" ]; then
        kill "$SRV_PID" 2>/dev/null
        for _ in $(seq 1 40); do
            kill -0 "$SRV_PID" 2>/dev/null || break
            sleep 0.25
        done
        kill -0 "$SRV_PID" 2>/dev/null && kill -9 "$SRV_PID" 2>/dev/null
        wait "$SRV_PID" 2>/dev/null
    fi
    # Never walk away leaving this port held: the thing behind it can
    # dispatch coding agents with elevated permissions.
    if port_busy; then
        printf '\033[31m  !! something is STILL listening on %s — investigate\033[0m\n' "$PORT"
    fi
    if [ "$FLAG_WAS" -eq 1 ]; then
        mkdir -p "$(dirname "$ENABLED_FLAG")" && : >> "$ENABLED_FLAG"
    else
        rm -f "$ENABLED_FLAG"
    fi
    if [ -z "$STT_WAS" ]; then
        for pid in $(stt_pids); do
            kill "$pid" 2>/dev/null && note "stopped the STT daemon this run started (pid $pid)"
        done
    fi
    [ -n "$SANDBOX" ] && rm -rf "$SANDBOX"
    return $rc
}
trap cleanup EXIT

say "Preflight"

if [ ! -x "$VENV_PY" ]; then
    bad "venv" "$VENV_PY is missing — the server and the harness both need it"
    printf '\n\033[1mResult: %d passed, %d failed\033[0m\n' "$PASS" "$FAIL"; exit 1
fi
if "$VENV_PY" -c "import websockets, fastapi, uvicorn, numpy" 2>/dev/null; then
    ok "deps (websockets + fastapi + uvicorn + numpy in the venv)"
else
    bad "deps" "the venv is missing websockets/fastapi/uvicorn/numpy"
    printf '\n\033[1mResult: %d passed, %d failed\033[0m\n' "$PASS" "$FAIL"; exit 1
fi

if port_busy; then
    bad "port-free" "something is already listening on ${PORT}; refusing to \
kill it. Stop ignis-web.service (or whatever holds it) and re-run."
    printf '\n\033[1mResult: %d passed, %d failed\033[0m\n' "$PASS" "$FAIL"; exit 1
fi
ok "port-free (${PORT} is ours)"

# Throwaway state. /dev/shm, not /tmp and emphatically not .voice/.
SANDBOX="$(mktemp -d /dev/shm/ignis-validate-web-XXXXXX)"
mkdir -p "${SANDBOX}/agents/jobs" "${SANDBOX}/bin"
SRV_LOG="${SANDBOX}/web.log"
CTL_LOG="${SANDBOX}/ctl.log"

# The controller stub. It intercepts exactly one thing — `ignis-ctl.py
# handle` — and records the env contract from docs/web-protocol.md §5 so it
# can be asserted; everything else is the real python3.
if [ "${IGNIS_WEB_EVAL_REAL_CTL:-0}" = "1" ]; then
    note "IGNIS_WEB_EVAL_REAL_CTL=1 — the REAL controller will run"
else
    cat > "${SANDBOX}/bin/python3" <<'STUB'
#!/usr/bin/env bash
for a in "$@"; do
    case "$a" in
    */ignis-ctl.py)
        { printf 'ARGV:'; printf ' %q' "$@"; printf '\n'
          printf 'ENV IGNIS_WEB=%s CONF=%s COMP=%s NO_SPEECH=%s AGENTS=%s NO_SPEAK=%s\n' \
              "${IGNIS_WEB:-}" "${IGNIS_STT_CONF:-}" "${IGNIS_STT_COMP:-}" \
              "${IGNIS_STT_NO_SPEECH:-}" "${IGNIS_AGENTS_DIR:-}" "${IGNIS_NO_SPEAK:-}"
        } >> "${IGNIS_CTL_STUB_LOG:-/dev/null}"
        # One magic phrase reproduces a gated transcript: empty stdout plus
        # the verdict line the real gates emit (docs/web-protocol.md §5.1).
        # The real controller's gates are validate-ignis.sh's business; what
        # this suite owns is that the line survives the trip to the browser.
        for t in "$@"; do
            case "$t" in
            *STUBNOISE*)
                echo "IGNIS-VERDICT: noise confidence -1.23" >&2
                exit 0 ;;
            esac
        done
        echo "stubbed controller reply"
        exit 0 ;;
    esac
done
exec /usr/bin/python3 "$@"
STUB
    chmod +x "${SANDBOX}/bin/python3"
    export PATH="${SANDBOX}/bin:${PATH}"
fi

# Same sandboxing contract as validate-ignis.sh: no test command may enter
# the live job registry or the live conversation history.
export IGNIS_AGENTS_DIR="${SANDBOX}/agents"
# The machine-wide half too — registry, privacy marks, locks, retired. The
# `rowops` suite really does mark sessions private and retire records, and it
# must do that to a scratch directory rather than to the panel the user is
# looking at. The suite refuses to run at all if this is unset.
export IGNIS_REGISTRY_ROOT="${SANDBOX}/registry-root"
mkdir -p "${IGNIS_REGISTRY_ROOT}/registry"
export IGNIS_NO_SPEAK=1
export IGNIS_PROJECT_ROOTS=""   # only the projects the suite creates
export IGNIS_WEB_DUCK=0            # never touch the user's PC audio levels
# ...and never touch the user's GPU. The fixture connects and disconnects
# dozens of times, and every drop to zero sessions would otherwise unload
# ollama and kill the SNAC daemon out from under the real service — the very
# models the later sections then cold-start again. The release logic is
# tested as a unit below (against a decoy process tree, no GPU involved).
export IGNIS_WEB_RELEASE_GPU=0
# The presence flag outlives the last socket by this many seconds in
# production (default 20) so a refresh or a wifi blink does not silence the
# whole machine. The suite connects and disconnects dozens of times and would
# otherwise spend minutes waiting out real windows, so it runs a short one —
# short enough to keep the fixture quick, long enough that
# `presence-lingers-after-close` can actually observe the flag being held.
# The presence assertions scale their own timeouts off this value.
export IGNIS_WEB_PRESENCE_LINGER=3
export IGNIS_WEB_LOG="$SRV_LOG"
export IGNIS_CTL_STUB_LOG="$CTL_LOG"
# ---------------------------------------------------------------------------
# The FRONT-END's half of the contract. Everything else in this file drives
# the server and asserts what comes back; nothing asserted what the PAGE puts
# on the socket, and since Phase 3b that is where the interesting behaviour
# is — the rules that keep a click safe (a folded row offers nothing, a
# private row offers one thing, a redraw cannot retarget an armed
# confirmation) live in web/app.js and the server has no way to check them.
#
# scripts/web-page-eval.js loads app.js unmodified into a DOM shim and
# asserts on the JSON it hands to WebSocket.send. It needs no server, no
# network and no state, so it runs before the server is started and in
# --quick too. `web/` itself still has no build step and no dependencies:
# node is the HARNESS's requirement, never the page's, and if it is absent
# this section says so rather than pretending the page was covered.
say "Front-end controls (web/app.js sends ops — protocol section 3.4)"
if command -v node >/dev/null 2>&1; then
    PAGE_OUT="${SANDBOX}/page.out"
    node "${REPO_DIR}/scripts/web-page-eval.js" > "$PAGE_OUT" 2>"${SANDBOX}/page.err"
    PN=0
    while read -r _tag nm st detail; do
        PN=$((PN + 1))
        if [ "$st" = "PASS" ]; then ok "$nm"; note "$detail"
        else bad "$nm" "$detail"; fi
    done < <(grep '^RESULT ' "$PAGE_OUT" 2>/dev/null)
    [ "$PN" -gt 0 ] || bad "page-suite" \
        "no assertions ran: $(tail -3 "${SANDBOX}/page.err" 2>/dev/null | tr '\n' ' ')"
else
    note "node is not installed — web/app.js was NOT asserted this run \
(the page does not need node; this harness does)"
fi

# Point the speech sink at THIS server, not at whatever holds the default
# port. Without it, running the suite on an alternate port (the only way to
# run it at all while ignis-web.service is up) sends the sink probes into the
# user's live session — they would be spoken aloud in his open tab, and the
# assertions would then fail against a log that never saw them.
export IGNIS_WEB_BASE="http://127.0.0.1:${PORT}"

"$VENV_PY" "$SERVER" --host 127.0.0.1 --port "$PORT" \
    > "${SANDBOX}/server.out" 2>&1 &
SRV_PID=$!

UP=0
for _ in $(seq 1 60); do
    sleep 0.5
    kill -0 "$SRV_PID" 2>/dev/null || break
    curl -sf -m 2 "http://127.0.0.1:${PORT}/healthz" >/dev/null 2>&1 && { UP=1; break; }
done
if [ "$UP" -eq 1 ]; then
    ok "server-up (pid ${SRV_PID}, sandbox ${SANDBOX})"
else
    bad "server-up" "$(tail -5 "${SANDBOX}/server.out" 2>/dev/null | tr '\n' ' ')"
    printf '\n\033[1mResult: %d passed, %d failed\033[0m\n' "$PASS" "$FAIL"; exit 1
fi

# Bind address is a security property, not a detail: 0.0.0.0 would put an
# agent dispatcher on the LAN behind nothing but the token.
LISTEN="$(ss -ltnH 2>/dev/null | awk '{print $4}' | grep ":${PORT}\$" | head -1)"
if [ "$LISTEN" = "127.0.0.1:${PORT}" ]; then
    ok "bind-loopback-only (${LISTEN})"
else bad "bind-loopback-only" "listening on '${LISTEN}', expected 127.0.0.1:${PORT}"; fi

if [ "$(stat -c '%a' "$TOKEN_FILE" 2>/dev/null)" = "600" ]; then
    ok "token-file-0600 (${TOKEN_FILE})"
else bad "token-file-0600" "mode $(stat -c '%a' "$TOKEN_FILE" 2>/dev/null || echo missing)"; fi

# ---------------------------------------------------------------------------
# web-eval.py emits one `RESULT <name> PASS|FAIL <detail>` line per
# assertion; render them in the house format, keeping the measured numbers.
run_suite() {
    local name="$1"; shift
    local out="${SANDBOX}/${name}.out" err="${SANDBOX}/${name}.err"
    "$VENV_PY" "$WEB_EVAL" --port "$PORT" --log "$SRV_LOG" --suite "$name" "$@" \
        > "$out" 2> "$err"
    local n=0 _tag nm st detail
    while read -r _tag nm st detail; do
        n=$((n + 1))
        if [ "$st" = "PASS" ]; then ok "$nm"; note "$detail"
        else bad "$nm" "$detail"; fi
    done < <(grep '^RESULT ' "$out" 2>/dev/null)
    [ "$n" -gt 0 ] || bad "${name}-suite" \
        "no assertions ran: $(tail -3 "$err" 2>/dev/null | tr '\n' ' ')"
}

say "Security (Host, Origin and token — on both HTTP routes and the WS upgrade)"
run_suite security

say "Presence (~/.config/voicemode/enabled follows the live session set)"
run_suite presence

# The whole point of the presence flag: every existing producer already
# checks it (agentspeak:68), so with no page open agentspeak must be
# genuinely silent — not merely quiet, but never reaching the sink at all.
NONCE="webvalidate$$"
BEFORE_SPEAK="$(grep -c . "$SPEAK_LOG" 2>/dev/null || echo 0)"
OUT="$("${REPO_DIR}/agentspeak" --raw --source validate-web -- \
       "silent probe ${NONCE}" 2>&1)"; RC=$?
AFTER_SPEAK="$(grep -c . "$SPEAK_LOG" 2>/dev/null || echo 0)"
if [ "$RC" -eq 0 ] && [ -z "${OUT// /}" ] \
    && ! grep -q "$NONCE" "$SPEAK_LOG" 2>/dev/null \
    && ! grep -q "$NONCE" "$SRV_LOG" 2>/dev/null \
    && [ "$(curl -sf -m2 "http://127.0.0.1:${PORT}/healthz" | jq -r .speaking)" = "false" ]; then
    ok "agentspeak-silent-no-session"
    note "rc=0, nothing logged, nothing queued (agentspeak.log ${BEFORE_SPEAK}->${AFTER_SPEAK})"
else
    bad "agentspeak-silent-no-session" \
        "rc=${RC} out='${OUT:0:60}' log ${BEFORE_SPEAK}->${AFTER_SPEAK}"
fi

# ...and the drop is DELIBERATE but never SILENT. akhil re-confirmed the
# policy on 2026-08-07 (drop, don't queue-and-replay), which makes this log
# line the only trace a lost reminder or job completion leaves behind — the
# difference between "working as designed" and "the pipeline is broken" when
# someone comes looking a day later.
DROP_NONCE="dropprobe$$"
TOK="$(cat "$TOKEN_FILE" 2>/dev/null)"
RESP="$(curl -s -m5 -X POST "http://127.0.0.1:${PORT}/speak" \
        -H "X-Ignis-Token: ${TOK}" -H 'Content-Type: application/json' \
        -d "{\"text\":\"${DROP_NONCE}\",\"source\":\"validate-web\"}" 2>/dev/null)"
if [ "$(jq -r '.queued' <<<"$RESP" 2>/dev/null)" = "false" ] \
    && [ "$(jq -r '.reason' <<<"$RESP" 2>/dev/null)" = "no-session" ] \
    && grep -q "dropped (no page open, validate-web)" "$SRV_LOG" \
    && grep -q "$DROP_NONCE" "$SRV_LOG"; then
    ok "no-session-drop-logged"
    note "$(grep "$DROP_NONCE" "$SRV_LOG" | tail -1 | cut -c1-100)"
else
    bad "no-session-drop-logged" "resp='${RESP:0:80}' log='$(grep -c "$DROP_NONCE" "$SRV_LOG" 2>/dev/null)'"
fi

say "Command layer on the wire (op/op-result, rid, confirm tokens)"
run_suite ops

# Never run until 2026-08-07, and that is the finding rather than an
# oversight to fix quietly: `suite_rowops` has existed in web-eval.py since
# the day the board became a control surface, it is listed in ALL_SUITES, and
# this script — which runs the suites one at a time — simply never named it.
# So the two properties a careless refactor would lose (a gated op changes
# nothing until it is confirmed; a confirmation is bound to the op AND the
# target) had a test that no invocation of this file ever executed.
say "Row actions (session ops, end to end against the registry)"
run_suite rowops

# The gated-transcript verdict (docs/web-protocol.md §5.1). It needs the stub,
# which owns the magic phrase that reproduces a gate deterministically — the
# REAL controller decides for itself what is noise, and a suite that depended
# on that decision would be asserting the heuristic (validate-ignis.sh's job)
# instead of the transport.
say "Transcript verdicts (silence from the controller arrives attributed)"
if [ "${IGNIS_WEB_EVAL_REAL_CTL:-0}" = "1" ]; then
    note "skipped verdict suite (real controller in use; the stub owns STUBNOISE)"
else
    run_suite verdict
fi

say "Audio round trip (eval clips -> WS -> STT daemon -> transcript)"
run_suite audio

# docs/web-protocol.md §5: the controller is handed the STT signals in the
# env, exactly as ignis-handsfree.py:511 did. Also a self-check that the
# sandbox really took: AGENTS must be the throwaway dir, never .voice/agents.
if [ "${IGNIS_WEB_EVAL_REAL_CTL:-0}" = "1" ]; then
    note "skipped ctl-env-contract (real controller in use, nothing recorded it)"
elif [ -s "$CTL_LOG" ] \
    && grep -q "ignis-ctl.py handle" "$CTL_LOG" \
    && grep -qE "IGNIS_WEB=1 CONF=-?[0-9.]+ COMP=[0-9.]+ NO_SPEECH=[0-9.]+" "$CTL_LOG" \
    && grep -q "AGENTS=${SANDBOX}/agents" "$CTL_LOG"; then
    ok "ctl-env-contract"
    note "$(grep '^ENV ' "$CTL_LOG" | tail -1)"
else
    bad "ctl-env-contract" "$(tail -2 "$CTL_LOG" 2>/dev/null | tr '\n' ' ')"
fi

# The scratch WAV is the highest-churn file in the pipeline and the reason
# /dev/shm exists in this design. It must land there, and never survive the
# request that made it.
# Older than a minute = leaked, not in flight: another client (the STT
# daemon serves the hands-free listener too) may legitimately have one open.
SHM_LEFT="$(find /dev/shm/ignis-web -name '*.wav' -mmin +1 2>/dev/null | wc -l)"
if [ -d /dev/shm/ignis-web ] && [ "$SHM_LEFT" -eq 0 ]; then
    ok "stt-scratch-in-tmpfs"
    note "/dev/shm/ignis-web exists and has leaked no WAVs (nothing under .voice/)"
else
    bad "stt-scratch-in-tmpfs" \
        "dir=$( [ -d /dev/shm/ignis-web ] && echo yes || echo no) leaked=${SHM_LEFT}"
fi

say "Push-to-talk gating"
run_suite ptt

say "Voiceprint gate (open mic drops a voice that isn't the enrolled one)"
run_suite voiceprint

say "Segmenter (constants must not drift from ignis-handsfree.py)"
R="$("$VENV_PY" - "$REPO_DIR" <<'PYEOF'
import importlib.util, os, sys
repo = sys.argv[1]
sys.path.insert(0, os.path.join(repo, "scripts"))
import ignis_segment as seg
spec = importlib.util.spec_from_file_location(
    "hf", os.path.join(repo, "scripts", "ignis-handsfree.py"))
hf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hf)
# docs/web-protocol.md §4: lifted with the constants and behaviour
# unchanged. That tuning cost real evenings (512 ms preroll for clipped
# soft onsets, 1400 ms silence because 900 ms cut the user off mid-thought).
for name in ("SR", "CHUNK", "VAD_WINDOW", "SPEECH_ON", "SPEECH_OFF",
             "PREROLL_FRAMES", "MIN_SEG_S"):
    a, b = getattr(seg, name), getattr(hf, name, None)
    assert b is not None, "%s is gone from ignis-handsfree.py" % name
    assert a == b, "%s drifted: segmenter=%r handsfree=%r" % (name, a, b)
# And the server must build it with the silence window the user asked for.
assert hf.CMD_SIL_MS == 1400, hf.CMD_SIL_MS
print("ok")
PYEOF
)"
if [ "$R" = "ok" ]; then ok "segmenter-constants"; else bad "segmenter-constants" "$R"; fi

# The other hand-duplicated wire constant, and the same treatment. The two
# files are different processes on different pythons, so VERDICT_PREFIX cannot
# be a shared symbol; if they drift, the server silently stops recognising the
# verdict and every gated transcript goes back to looking like a hang.
say "Verdict prefix (ignis-ctl.py <-> ignis-web.py must agree)"
R="$("$VENV_PY" - "$REPO_DIR" <<'PYEOF'
import importlib.util, os, re, sys
repo = sys.argv[1]
spec = importlib.util.spec_from_file_location(
    "ignis_web", os.path.join(repo, "scripts", "ignis-web.py"))
web = importlib.util.module_from_spec(spec)
spec.loader.exec_module(web)
# The controller is stdlib-only but imports ignis_ops etc; read the literal
# rather than importing it under the venv python.
src = open(os.path.join(repo, "scripts", "ignis-ctl.py")).read()
m = re.search(r'^VERDICT_PREFIX = "([^"]+)"', src, re.M)
assert m, "ignis-ctl.py no longer defines VERDICT_PREFIX"
assert m.group(1) == web.VERDICT_PREFIX, \
    "drifted: ctl=%r web=%r" % (m.group(1), web.VERDICT_PREFIX)
# And it must be emitted only for the transport that renders it.
assert 'os.environ.get("IGNIS_WEB") != "1"' in src, \
    "emit_verdict no longer gates on IGNIS_WEB"
print("ok")
PYEOF
)"
if [ "$R" = "ok" ]; then ok "verdict-prefix-agrees"; else bad "verdict-prefix-agrees" "$R"; fi

say "Speech queue TTL semantics"
R="$("$VENV_PY" - "$REPO_DIR" <<'PYEOF'
import importlib.util, os, sys, time
repo = sys.argv[1]
spec = importlib.util.spec_from_file_location(
    "ignis_web", os.path.join(repo, "scripts", "ignis-web.py"))
web = importlib.util.module_from_spec(spec)
spec.loader.exec_module(web)
# The --ttl agentspeak had on the flock, moved onto the server queue:
# filler that waited longer than its TTL is worse than silence.
u = web.Utterance("bear with me", 20, "test")
u.queued_at = time.time() - 45
assert u.expired(), "a 45s-old utterance with ttl=20 must be expired"
u.queued_at = time.time() - 5
assert not u.expired(), "a 5s-old utterance with ttl=20 must still be fresh"
# Real replies never set a TTL and must never be dropped, however long
# they waited.
r = web.Utterance("the actual answer", None, "test")
r.queued_at = time.time() - 3600
assert not r.expired(), "an utterance with no TTL must never expire"
print("ok")
PYEOF
)"
if [ "$R" = "ok" ]; then ok "ttl-semantics-unit"; else bad "ttl-semantics-unit" "$R"; fi

say "GPU release on last disconnect (akhil, 2026-08-07: immediate, no grace)"
# Two decoys stand in for the real process tree, so this runs with no GPU,
# no container and no daemon involved. They are the exact shapes that have
# cost this repo three incidents' worth of `pkill -f` collateral:
#   A — a shell whose cmdline merely CONTAINS "speak.py serve" (a wrapper, or
#       for that matter the killing command itself). `pkill -f "speak.py
#       serve"` kills it; the daemon keeps every byte of VRAM.
#   B — a real python running a file genuinely called speak.py, at a
#       different path. Right argv shape, wrong program.
DECOY_DIR="${SANDBOX}/decoy"
mkdir -p "$DECOY_DIR"
printf 'import time\ntime.sleep(120)\n' > "${DECOY_DIR}/speak.py"
# `; true` keeps bash from exec'ing away and taking the incriminating
# cmdline with it — the whole point of this decoy is the cmdline.
bash -c 'sleep 120; true' bash "${REPO_DIR}/orpheus/speak.py" serve &
DECOY_A=$!
"$VENV_PY" "${DECOY_DIR}/speak.py" serve &
DECOY_B=$!
sleep 0.5
# Prove the decoys are real bait: this is what the reference implementation
# in ignis-gamemode.sh would sweep up.
PKILL_WOULD_HIT="$(pgrep -f 'speak\.py serve' 2>/dev/null | tr '\n' ' ')"
R="$(DECOY_A="$DECOY_A" DECOY_B="$DECOY_B" "$VENV_PY" - "$REPO_DIR" <<'PYEOF'
import importlib.util, os, subprocess, sys, threading
repo = sys.argv[1]
spec = importlib.util.spec_from_file_location(
    "ignis_web", os.path.join(repo, "scripts", "ignis-web.py"))
web = importlib.util.module_from_spec(spec)
spec.loader.exec_module(web)
# The teardown narrates itself on stdout, which is this heredoc's result
# channel. Send it to stderr so a PASS stays a bare "ok" and the narration
# is still there in the .err file when something fails.
web.log = lambda msg: print(msg, file=sys.stderr)

# --- the matcher: precise argv shape, never a substring sweep -------------
pids = web._snac_daemon_pids()
for name in ("DECOY_A", "DECOY_B"):
    pid = int(os.environ[name])
    assert pid not in pids, "%s (pid %d) was matched — pkill -f collateral" % (name, pid)
assert os.getpid() not in pids, "the matcher matched its own process"

# --- the kill switch ------------------------------------------------------
real_release = web._release_gpu_blocking
calls = []
web.RELEASE_GPU = False
web._release_gpu_blocking = lambda: calls.append("ran")
web.release_gpu_soon()
assert not calls, "IGNIS_WEB_RELEASE_GPU=0 did not disable the teardown"
web.RELEASE_GPU = True
web._release_gpu_blocking = real_release

# --- the teardown itself, with both halves stubbed ------------------------
ran = {"ollama": 0, "snac": 0}
real_run = subprocess.run

def fake_run(args, **kw):
    if args and str(args[0]).endswith("ollama.sh"):
        ran["ollama"] += 1
        return subprocess.CompletedProcess(args, 0, b"Models unloaded\n", b"")
    return real_run(args, **kw)

web.subprocess.run = fake_run
web._stop_snac_blocking = lambda: ran.__setitem__("snac", ran["snac"] + 1) or 1

# 1. No sessions: both halves run.
web.hub.sessions = {}
web._release_gpu_blocking()
assert ran == {"ollama": 1, "snac": 1}, ran

# 2. A tab is already back before the thread is picked up: abort, do nothing.
web.hub.sessions = {"s1": object()}
web._release_gpu_blocking()
assert ran == {"ollama": 1, "snac": 1}, "teardown ran under a live page: %r" % (ran,)

# 3. A tab reconnects DURING the teardown (between the ollama unload and the
#    SNAC kill). The session count is re-read at the point of action, so the
#    destructive half must not happen.
web.hub.sessions = {}

def racing_run(args, **kw):
    web.hub.sessions["late"] = object()      # a page arrives mid-unload
    return fake_run(args, **kw)

web.subprocess.run = racing_run
web._release_gpu_blocking()
assert ran["ollama"] == 2, ran
assert ran["snac"] == 1, "SNAC was killed after a page reconnected: %r" % (ran,)
web.subprocess.run = fake_run

# 4. Idempotent: a second teardown while one is in flight is a no-op, not a
#    double kill.
web.hub.sessions = {}
web.GPU_LOCK.acquire()
t = threading.Thread(target=web._release_gpu_blocking)
t.start(); t.join(5)
assert not t.is_alive(), "a concurrent teardown blocked instead of skipping"
assert ran == {"ollama": 2, "snac": 1}, "it ran twice: %r" % (ran,)
web.GPU_LOCK.release()

# --- the wiring: it fires when the session count reaches zero -------------
fired = []
web.release_gpu_soon = lambda: fired.append(1)
web.presence_set = lambda: None
web.presence_clear = lambda: None


class FakeSess:
    def __init__(self, sid):
        self.id, self.ip = sid, "test"


a, b = FakeSess("aaa"), FakeSess("bbb")
web.hub.sessions, web.hub.order = {}, []
web.hub.add(a); web.hub.add(b)
web.hub.remove(a)
assert not fired, "released the GPU while a tab was still open"
web.hub.remove(b)
assert len(fired) == 1, "last disconnect did not release the GPU: %r" % (fired,)
print("ok")
PYEOF
)"
kill "$DECOY_A" "$DECOY_B" 2>/dev/null
wait "$DECOY_A" "$DECOY_B" 2>/dev/null
if [ "$R" = "ok" ]; then
    ok "gpu-release-unit"
    note "decoys ${DECOY_A}/${DECOY_B} unmatched; \`pgrep -f 'speak.py serve'\` \
would have hit: ${PKILL_WOULD_HIT:-nothing}"
else bad "gpu-release-unit" "$R"; fi

if [ "$QUICK" -eq 1 ]; then
    echo
    note "--quick: skipped the speech sink, barge-in and TTL suites (they synthesise real speech)"
    printf '\033[1mResult: %d passed, %d failed\033[0m\n' "$PASS" "$FAIL"
    [ "$FAIL" -eq 0 ]
    exit
fi

if [ ! -S "$SNAC_SOCK" ] && ! curl -sf -m 2 "http://localhost:8000/api/tags" >/dev/null 2>&1; then
    note "SNAC daemon and ollama are both down; the next three sections will \
cold-start them (up to ~90s each)"
fi

say "Speech sink shim (_speak_raw -> POST /speak, with agentspeak's --ttl)"
# Hold one session open so everything gated on "a page is open" is live,
# then speak through the real agentspeak -> _speak_raw path and prove the
# POST landed here rather than on the PC speakers. This is the one place
# the two files the migration modified are exercised end to end.
NONCE="shimprobe$$"
"$VENV_PY" "$WEB_EVAL" --port "$PORT" --hold 45 \
    > "${SANDBOX}/hold.out" 2> "${SANDBOX}/hold.err" &
HOLD_PID=$!
HELD=0
for _ in $(seq 1 40); do
    sleep 0.25
    [ "$(curl -sf -m2 "http://127.0.0.1:${PORT}/healthz" | jq -r .sessions)" = "1" ] \
        && { HELD=1; break; }
done
if [ "$HELD" -eq 1 ]; then
    ok "session-held (a page is open, as far as every producer can tell)"
    if [ -f "$ENABLED_FLAG" ]; then ok "presence-flag-visible-to-producers"
    else bad "presence-flag-visible-to-producers" "$ENABLED_FLAG missing while a session is open"; fi

    # No --force: this must pass the kill-switch check on its own, which is
    # the whole point of the presence flag.
    "${REPO_DIR}/agentspeak" --raw --ttl 9 --source validate-web -- \
        "${NONCE} routed through the browser" >/dev/null 2>&1
    RC=$?
    for _ in $(seq 1 20); do
        grep -q "$NONCE" "$SRV_LOG" 2>/dev/null && break
        sleep 0.25
    done
    LINE="$(grep "$NONCE" "$SRV_LOG" 2>/dev/null | head -1)"
    if [ "$RC" -eq 0 ] && grep -q "speak queued (validate-web, ttl=9)" <<<"$LINE"; then
        ok "speak-sink-web"
        note "${LINE#* }"
    else
        bad "speak-sink-web" "rc=${RC} log='${LINE:-<nothing queued>}'"
    fi
else
    bad "session-held" "could not open a session: $(tail -2 "${SANDBOX}/hold.err" | tr '\n' ' ')"
fi
kill "$HOLD_PID" 2>/dev/null; wait "$HOLD_PID" 2>/dev/null

say "Barge-in (flush-to-silence, measured)"
run_suite bargein

say "TTL (an over-age queued utterance is dropped, not spoken late)"
run_suite ttl

echo
printf '\033[1mResult: %d passed, %d failed\033[0m\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
