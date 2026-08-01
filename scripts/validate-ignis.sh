#!/usr/bin/env bash
# Automated validation of the Ignis master controller.
#
#   scripts/validate-ignis.sh            full suite (dispatches real agent jobs)
#   scripts/validate-ignis.sh --quick    skip the slow agent round-trips
#
# Most checks run with IGNIS_NO_SPEAK=1; the final check exercises real speech.
set -uo pipefail

REPO_DIR="/var/mnt/hdd/tts-amd"
CTL="${REPO_DIR}/scripts/ignis-ctl.py"
REG_DIR="${REPO_DIR}/.voice/agents/registry"
SPEAK_LOG="${REPO_DIR}/.voice/agentspeak.log"
QUICK=0
[ "${1:-}" = "--quick" ] && QUICK=1

# ALL mutable controller state goes to a throwaway dir: test commands must
# never enter the live conversation history (a test's elevated command was
# once resurrected by the clarifier when the user said "yes, please proceed").
export IGNIS_AGENTS_DIR="$(mktemp -d /tmp/ignis-validate-XXXXXX)"
trap 'rm -rf "$IGNIS_AGENTS_DIR"' EXIT
JOBS_DIR="${IGNIS_AGENTS_DIR}/jobs"
mkdir -p "$JOBS_DIR"

PASS=0; FAIL=0
ok()   { PASS=$((PASS+1)); printf '  \033[32mPASS\033[0m %s\n' "$1"; }
bad()  { FAIL=$((FAIL+1)); printf '  \033[31mFAIL\033[0m %s — %s\n' "$1" "$2"; }
say()  { printf '\033[1m== %s\033[0m\n' "$1"; }

export IGNIS_NO_SPEAK=1

say "Intent routing (local LLM)"
R="$(python3 "$CTL" route "what are my agents up to" 2>/dev/null)"
[ "$(jq -r .intent <<<"$R")" = "status" ] \
    && ok "route-status" || bad "route-status" "$R"

R="$(python3 "$CTL" route "have claude write a haiku in tts amd" 2>/dev/null)"
if [ "$(jq -r .intent <<<"$R")" = "dispatch" ] && [ "$(jq -r .agent <<<"$R")" = "claude" ] \
    && jq -r '.project // ""' <<<"$R" | grep -qi "tts"; then
    ok "route-dispatch"
else bad "route-dispatch" "$R"; fi

R="$(python3 "$CTL" route "stop task three" 2>/dev/null)"
[ "$(jq -r .intent <<<"$R")" = "stop" ] \
    && ok "route-stop" || bad "route-stop" "$R"

R="$(python3 "$CTL" route "what did task three change" 2>/dev/null)"
[ "$(jq -r .intent <<<"$R")" = "diff" ] \
    && ok "route-diff" || bad "route-diff" "$R"

R="$(python3 "$CTL" route "undo what task two did" 2>/dev/null)"
[ "$(jq -r .intent <<<"$R")" = "undo" ] \
    && ok "route-undo" || bad "route-undo" "$R"

R="$(python3 "$CTL" route "remind me in 20 minutes to stretch" 2>/dev/null)"
if [ "$(jq -r .intent <<<"$R")" = "reminder" ] \
    && jq -r '.when // ""' <<<"$R" | grep -q "20 minutes"; then
    ok "route-reminder"
else bad "route-reminder" "$R"; fi

R="$(python3 "$CTL" route "delete old branches in tts amd with full permissions" 2>/dev/null)"
[ "$(jq -r '.elevated // false' <<<"$R")" = "true" ] \
    && ok "route-elevated" || bad "route-elevated" "$R"

R="$(python3 "$CTL" route "good evening ignis" 2>/dev/null)"
[ "$(jq -r .intent <<<"$R")" = "chat" ] \
    && ok "route-chat" || bad "route-chat" "$R"

say "Agent registry"
"${REPO_DIR}/scripts/agent-registry.sh" upsert testkind ses-123 "dir=/tmp" "status=idle" "last_message=hello there"
if "${REPO_DIR}/scripts/agent-registry.sh" list \
    | jq -e '.[] | select(.kind == "testkind" and .session_id == "ses-123" and .status == "idle")' >/dev/null; then
    ok "registry-roundtrip"
else bad "registry-roundtrip" "record not found after upsert"; fi
rm -f "${REG_DIR}/testkind-ses-123.json"

say "Claude hooks feed the registry"
printf '{"session_id":"validate-reg","cwd":"/tmp","last_assistant_message":"registry test reply"}' \
    | VOICEMODE_TEST=1 bash "${REPO_DIR}/scripts/claude-stop-hook.sh" >/dev/null 2>&1
if [ -f "${REG_DIR}/claude-validate-reg.json" ] \
    && [ "$(jq -r .status "${REG_DIR}/claude-validate-reg.json")" = "idle" ]; then
    ok "stop-hook-registry"
else bad "stop-hook-registry" "no registry record from stop hook"; fi
rm -f "${REG_DIR}/claude-validate-reg.json"

printf '{"session_id":"validate-reg2","cwd":"/tmp","hook_event_name":"SessionStart"}' \
    | bash "${REPO_DIR}/scripts/claude-session-hook.sh" >/dev/null 2>&1
if [ "$(jq -r .status "${REG_DIR}/claude-validate-reg2.json" 2>/dev/null)" = "running" ]; then
    ok "session-hook-registry"
else bad "session-hook-registry" "no running record from SessionStart hook"; fi
rm -f "${REG_DIR}/claude-validate-reg2.json"

say "Job stop mechanics"
mkdir -p "$JOBS_DIR"
setsid sleep 300 &
SLPID=$!
cat > "${JOBS_DIR}/job-9999.json" <<EOF
{"id": 9999, "agent": "claude", "project": "validate", "dir": "/tmp",
 "prompt": "fake", "status": "running", "pid": ${SLPID},
 "started": $(date +%s), "updated": $(date +%s)}
EOF
OUT="$(python3 "$CTL" stop-job 9999 2>/dev/null)"
sleep 1
if ! kill -0 "$SLPID" 2>/dev/null \
    && [ "$(jq -r .status "${JOBS_DIR}/job-9999.json")" = "stopped" ]; then
    ok "job-stop"
else bad "job-stop" "$OUT (pid alive: $(kill -0 "$SLPID" 2>/dev/null && echo yes || echo no))"; fi
rm -f "${JOBS_DIR}/job-9999.json" "${JOBS_DIR}/job-9999.log"

say "Conversation focus resolves vague targets"
NOW=$(date +%s)
printf '{"id":9997,"agent":"claude","project":"older","dir":"/tmp","prompt":"x","status":"done","started":%s,"updated":%s}' "$NOW" "$NOW" > "${JOBS_DIR}/job-9997.json"
printf '{"id":9998,"agent":"claude","project":"newer","dir":"/tmp","prompt":"y","status":"done","started":%s,"updated":%s}' "$NOW" "$NOW" > "${JOBS_DIR}/job-9998.json"
printf '{"job_id":9997,"ts":%s}' "$NOW" > "${IGNIS_AGENTS_DIR}/focus.json"
R="$(python3 "$CTL" resolve 2>/dev/null)"
[ "$(jq -r .job_id <<<"$R")" = "9997" ] \
    && ok "focus-resolution" || bad "focus-resolution" "$R (expected focused 9997 over newer 9998)"
rm -f "${JOBS_DIR}/job-9997.json" "${JOBS_DIR}/job-9998.json" "${IGNIS_AGENTS_DIR}/focus.json"

say "Elevated dispatch requires confirmation"
OUT="$(python3 "$CTL" handle "have claude delete stale branches in tts amd with full permissions" 2>/dev/null)"
PJ="$(ls -t "$JOBS_DIR"/job-*.json 2>/dev/null | head -1)"
if grep -qi "full permissions" <<<"$OUT" && [ -n "$PJ" ] \
    && [ "$(jq -r .status "$PJ")" = "pending" ] && [ "$(jq -r .perm "$PJ")" = "edits" ]; then
    ok "elevated-pending"
else bad "elevated-pending" "$OUT"; fi
# Expire the pending request and check confirm refuses it (never actually runs).
jq '.expires = 1' "${IGNIS_AGENTS_DIR}/pending.json" > "${IGNIS_AGENTS_DIR}/pending.json.tmp" \
    && mv "${IGNIS_AGENTS_DIR}/pending.json.tmp" "${IGNIS_AGENTS_DIR}/pending.json"
OUT="$(python3 "$CTL" handle "confirm" 2>/dev/null)"
if grep -qiE "lapsed|expired|window closed" <<<"$OUT" && [ "$(jq -r .status "$PJ")" = "pending" ]; then
    ok "confirm-lapse"
else bad "confirm-lapse" "$OUT"; fi
rm -f "$PJ" "${PJ%.json}.log"

# A low-confidence confirm phrase during a live pending elevation must be
# silently ignored (2026-07-21: FAST_PATH exempted "go ahead"/"do it" from
# every confidence gate, so a TV line inside the 120s window could have
# elevated a job to bypassPermissions). The pending request must survive
# for the user's clean repeat.
NOW=$(date +%s)
cat > "${JOBS_DIR}/job-9996.json" <<EOF
{"id": 9996, "agent": "claude", "dir": "/tmp", "prompt": "noop", "status": "pending", "perm": "edits", "updated": ${NOW}}
EOF
printf '{"job_id":9996,"continue":null,"expires":%s}' "$((NOW + 100))" \
    > "${IGNIS_AGENTS_DIR}/pending.json"
OUT="$(IGNIS_STT_CONF=-0.85 python3 "$CTL" handle "go ahead" 2>/dev/null)"
if [ -z "$OUT" ] && [ -f "${IGNIS_AGENTS_DIR}/pending.json" ] \
    && [ "$(jq -r .status "${JOBS_DIR}/job-9996.json")" = "pending" ]; then
    ok "confirm-conf-gate"
else bad "confirm-conf-gate" "out=${OUT:-<empty>} pending=$(ls "${IGNIS_AGENTS_DIR}/pending.json" 2>&1)"; fi
rm -f "${JOBS_DIR}/job-9996.json" "${IGNIS_AGENTS_DIR}/pending.json"

# A dispatch that names no project must ASK, not silently run in the main
# repo (2026-07-20: three other-repo tasks failed in tts-amd and one agent
# invented an entire feature in the repo root rather than admit the
# mismatch). The question goes through clarify-pending so the spoken
# answer merges with the original command.
OUT="$(python3 "$CTL" dispatch --agent claude --instruction "add a webinar page" 2>/dev/null)"
if grep -qi "which project" <<<"$OUT" && [ -f "${IGNIS_AGENTS_DIR}/clarify-pending.json" ] \
    && [ -z "$(ls "$JOBS_DIR"/job-*.json 2>/dev/null)" ]; then
    ok "dispatch-asks-project"
else bad "dispatch-asks-project" "$OUT"; fi
rm -f "${IGNIS_AGENTS_DIR}/clarify-pending.json"

say "Undo intent (two-step, working-tree only)"
UDIR="$(mktemp -d /tmp/ignis-validate-undo-XXXXXX)"
git -C "$UDIR" init -q
echo hello > "$UDIR/greeting.txt"
git -C "$UDIR" add -A
git -C "$UDIR" -c user.email=t@t -c user.name=t commit -qm init
sleep 1
NOW=$(date +%s)
echo vandalized > "$UDIR/greeting.txt"
echo fresh > "$UDIR/newfile.txt"
cat > "${JOBS_DIR}/job-9994.json" <<EOF
{"id": 9994, "agent": "claude", "dir": "${UDIR}", "prompt": "x", "status": "done", "name": "Testchar", "started": ${NOW}, "updated": ${NOW}}
EOF
OUT="$(python3 "$CTL" undo "task 9994" 2>/dev/null)"
if grep -q "2 files" <<<"$OUT" && grep -qi "confirm" <<<"$OUT" \
    && [ "$(jq -r .action "${IGNIS_AGENTS_DIR}/pending.json" 2>/dev/null)" = "undo" ]; then
    ok "undo-pending"
else bad "undo-pending" "$OUT"; fi
OUT="$(python3 "$CTL" handle "confirm" 2>/dev/null)"
if grep -qi "discarded" <<<"$OUT" && [ "$(cat "$UDIR/greeting.txt")" = "hello" ] \
    && [ ! -f "$UDIR/newfile.txt" ] \
    && [ "$(jq -r .status "${JOBS_DIR}/job-9994.json")" = "undone" ]; then
    ok "undo-executes"
else bad "undo-executes" "$OUT greeting=$(cat "$UDIR/greeting.txt" 2>/dev/null)"; fi
# Committed work is refused — voice never reverts commits.
echo again > "$UDIR/greeting.txt"
git -C "$UDIR" add -A && git -C "$UDIR" -c user.email=t@t -c user.name=t commit -qm more
OUT="$(python3 "$CTL" undo "task 9994" 2>/dev/null)"
if grep -qi "commit" <<<"$OUT" && grep -qi "hands" <<<"$OUT"; then
    ok "undo-refuses-commits"
else bad "undo-refuses-commits" "$OUT"; fi
rm -rf "$UDIR" "${JOBS_DIR}/job-9994.json" "${IGNIS_AGENTS_DIR}/focus.json" "${IGNIS_AGENTS_DIR}/pending.json"

say "Reminder time parsing"
R=ok
[ "$(python3 "$CTL" parse-when "in 20 minutes")" = "1200" ] || R="in-20-min"
[ "$(python3 "$CTL" parse-when "in twenty five minutes")" = "1500" ] || R="twenty-five"
[ "$(python3 "$CTL" parse-when "in half an hour")" = "1800" ] || R="half-hour"
[ "$(python3 "$CTL" parse-when "for five minutes")" = "300" ] || R="timer-for"
[ "$(python3 "$CTL" parse-when "gibberish o clock")" = "-1" ] || R="unparseable"
S="$(python3 "$CTL" parse-when "at 6 pm")"
{ [ "$S" -gt 0 ] && [ "$S" -le 86400 ]; } || R="at-6pm"
if [ "$R" = "ok" ]; then ok "reminder-parse"; else bad "reminder-parse" "$R"; fi

# Set -> list -> cancel round-trip on a real transient unit (10 min out,
# cancelled immediately — nothing survives the test).
R="$(python3 - "$CTL" <<'PYEOF'
import importlib.util, sys
spec = importlib.util.spec_from_file_location("ctl", sys.argv[1])
ctl = importlib.util.module_from_spec(spec); spec.loader.exec_module(ctl)
a = ctl.do_reminder({"when": "in 10 minutes", "text": "validate suite ping"})
b = ctl.do_reminders({})
c = ctl.do_reminders({"setting": "cancel", "target": "validate suite"})
d = ctl.do_reminders({})
assert "10 minutes" in a, a
assert "validate suite ping" in b and "pending" in b, b
assert "Cancelled" in c, c
assert d == "No reminders pending.", d
print("ok")
PYEOF
)"
if [ "$R" = "ok" ]; then ok "reminder-cycle"; else bad "reminder-cycle" "$R"; fi

say "Diff intent (what a task changed, straight from git)"
DDIR="$(mktemp -d /tmp/ignis-validate-diff-XXXXXX)"
git -C "$DDIR" init -q
echo hello > "$DDIR/greeting.txt"
git -C "$DDIR" add -A
git -C "$DDIR" -c user.email=t@t -c user.name=t commit -qm init
echo more >> "$DDIR/greeting.txt"
echo fresh > "$DDIR/newfile.txt"
NOW=$(date +%s)
cat > "${JOBS_DIR}/job-9995.json" <<EOF
{"id": 9995, "agent": "claude", "dir": "${DDIR}", "prompt": "x", "status": "done", "name": "Testchar", "started": $((NOW - 60)), "updated": ${NOW}}
EOF
OUT="$(python3 "$CTL" diff "task 9995" 2>/dev/null)"
if grep -q "2 files changed" <<<"$OUT" && grep -q "greeting.txt" <<<"$OUT" \
    && grep -q "newfile.txt" <<<"$OUT" && grep -q "1 brand new" <<<"$OUT"; then
    ok "diff-report"
else bad "diff-report" "$OUT"; fi
# A pristine repo reports "nothing", never invents changes.
git -C "$DDIR" add -A && git -C "$DDIR" -c user.email=t@t -c user.name=t commit -qm wip
OUT="$(python3 "$CTL" diff "task 9995" 2>/dev/null)"
if grep -qi "commit" <<<"$OUT" && ! grep -qi "file.* changed" <<<"$OUT"; then
    ok "diff-clean-tree"
else bad "diff-clean-tree" "$OUT"; fi
rm -rf "$DDIR" "${JOBS_DIR}/job-9995.json" "${IGNIS_AGENTS_DIR}/focus.json"

say "Clarification layer (GLM turbo, cloud)"
R="$(python3 "$CTL" clarify "status report" 2>/dev/null)"
if jq -e '.command' <<<"$R" >/dev/null 2>&1 && ! jq -e '.question' <<<"$R" >/dev/null 2>&1; then
    ok "clarify-passthrough"
else bad "clarify-passthrough" "$R"; fi

# "court sessions" is STT damage; a good outcome either fixes the words
# ("Claude Code sessions") or maps the intent to controller vocabulary
# ("status report") — both count.
R="$(python3 "$CTL" clarify "How many Claude court sessions are there" 2>/dev/null)"
if jq -r '.command // ""' <<<"$R" | grep -qiE "code|status|session"; then
    ok "clarify-stt-fix"
else bad "clarify-stt-fix" "$R"; fi

# GLM asks ~85-90% of the time on this borderline case; allow one retry
# so residual model nondeterminism doesn't fail the suite.
R="$(python3 "$CTL" clarify "have claude implement the feature bob suggested at lunch" 2>/dev/null)"
jq -e '.question' <<<"$R" >/dev/null 2>&1 \
    || R="$(python3 "$CTL" clarify "have claude implement the feature bob suggested at lunch" 2>/dev/null)"
if jq -e '.question' <<<"$R" >/dev/null 2>&1; then
    ok "clarify-asks"
else bad "clarify-asks" "$R"; fi

say "Media-noise gates (2026-07-18 phantom-conversation regression)"
# Whisper hallucination loop: one phrase repeated at HIGH confidence used to
# sail past clarify into route/chat. The deterministic gate in handle() must
# discard it with no output at all.
OUT="$(python3 "$CTL" handle "it's on you, it's on you, it's on you, it's on you, it's on you" 2>/dev/null)"
if [ -z "$OUT" ]; then ok "noise-gate-loop"; else bad "noise-gate-loop" "$OUT"; fi

# Hotword salad: whisper hallucinating its bias vocabulary as a comma-list
# (verbatim from 21:17 2026-07-18 — it woke him and reached chat).
OUT="$(python3 "$CTL" handle "amd, Orpheus, Whisper, ollama, GLM, Qwen, voicemode, distrobox," 2>/dev/null)"
if [ -z "$OUT" ]; then ok "noise-gate-salad"; else bad "noise-gate-salad" "$OUT"; fi

# Per-command confidence via env must beat the stt-last side-channel:
# a low-conf utterance is discarded even when stt-last.json is stale or
# frozen (2026-07-20 ntfs3 wedge disabled its updates mid-evening).
OUT="$(IGNIS_STT_CONF=-1.5 python3 "$CTL" handle "hello there my friend how are you" 2>/dev/null)"
if [ -z "$OUT" ]; then ok "conf-env-gate"; else bad "conf-env-gate" "$OUT"; fi

# handsfree looks_like_noise(): repetition and low STT confidence are noise;
# a normal command at normal confidence is not. Same venv the service uses
# (host python3 lacks numpy).
R="$("${REPO_DIR}/.venv/bin/python" - "$REPO_DIR" <<'PYEOF'
import importlib.util, sys
spec = importlib.util.spec_from_file_location(
    "hf", sys.argv[1] + "/scripts/ignis-handsfree.py")
hf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hf)
assert hf.looks_like_noise("please say hi to me no please say hi to me please say hi to me", -0.2)
assert hf.looks_like_noise("what is the weather like today", -1.5)
assert hf.looks_like_noise("Ignis, amd, Orpheus, Whisper, ollama, GLM, Qwen, voicemode, distrobox,", -0.2)
assert hf.looks_like_noise("Ignis, Rydia, Lulu, Desktop", -0.2)
assert not hf.looks_like_noise("stop task three and give me a status report", -0.3)
assert not hf.looks_like_noise("stop tasks one, two, three", -0.3)
assert not hf.looks_like_noise("hello", None)
# Whisper's own signals (captured 2026-07-21): degenerate repetition
# compresses hugely even at HIGH confidence ("ehehehe..." -0.049 beat
# every conf gate); high no_speech_prob + mediocre conf = non-speech.
assert hf.looks_like_noise("ehehehehe hahahaha", -0.05, 8.0, 0.1)
assert hf.looks_like_noise("thanks for watching", -0.6, 1.1, 0.9)
# But a clean command never trips them, and a soft real command is not
# dropped on no_speech alone when confidence is decent:
assert not hf.looks_like_noise("status report", -0.3, 0.97, 0.01)
assert not hf.looks_like_noise("stop task two", -0.2, 1.0, 0.7)
print("ok")
PYEOF
)"
if [ "$R" = "ok" ]; then ok "noise-heuristic"; else bad "noise-heuristic" "$R"; fi

# Post-ASR vocab correction (2026-07-25, Parakeet engine prep): mangled
# hotword forms map back to canonical spelling, aliases cover what
# character fuzz can't, and plain speech is never touched.
R="$("${REPO_DIR}/.venv/bin/python" - "$REPO_DIR" <<'PYEOF'
import importlib.util, sys
sys.path.insert(0, sys.argv[1] + "/orpheus")
spec = importlib.util.spec_from_file_location(
    "tr", sys.argv[1] + "/orpheus/transcribe.py")
tr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tr)
hot = "claude, opencode, tts-amd, distrobox, worktree, Qwen"
fix = lambda s: tr.fix_vocab(s, hot)[0]
assert fix("Tell the Occam code session to stop") \
    == "Tell the opencode session to stop"
assert fix("What is the status of the Distro Box container?") \
    == "What is the status of the distrobox container?"
assert fix("commit the work tree changes") \
    == "commit the worktree changes"
# A window that merely CONTAINS a term must not swallow its neighbours:
assert fix("Tell the opencode session to stop") \
    == "Tell the opencode session to stop"
# Plain speech passes through untouched:
for s in ("the queen said hello", "start an open task",
          "have a word with them"):
    assert fix(s) == s, s
print("ok")
PYEOF
)"
if [ "$R" = "ok" ]; then ok "fix-vocab"; else bad "fix-vocab" "$R"; fi

# Gray-band wake demotion (2026-07-20): coherent media lines that clear every
# noise gate ("Ignis, that's a good one." conf -0.791) must fall back to a
# bare "Sir?" confirm while media chatter is audible — and ONLY then.
R="$("${REPO_DIR}/.venv/bin/python" - "$REPO_DIR" <<'PYEOF'
import importlib.util, sys
spec = importlib.util.spec_from_file_location(
    "hf", sys.argv[1] + "/scripts/ignis-handsfree.py")
hf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hf)
# The three live leaks (2026-07-20 20:47-21:39) all demote under media:
assert hf.wake_demote("we keepin' out Nile, baby", -0.864, True)
assert hf.wake_demote("that's a good one.", -0.791, True)
# Same words in a quiet room still run (no media, no demotion):
assert not hf.wake_demote("that's a good one.", -0.791, False)
# Clear speech runs even during media:
assert not hf.wake_demote("status report", -0.35, True)
# Bare wake / missing conf never demote (ack path handles them):
assert not hf.wake_demote("", -0.74, True)
assert not hf.wake_demote("status report", None, True)
# room_has_media: 3 chatter events inside the window trip it, stale don't:
for t in (1000.0, 1010.0, 1020.0):
    hf.note_chatter(t)
assert hf.room_has_media(1030.0)
assert not hf.room_has_media(1030.0 + hf.MEDIA_WINDOW_S + 1)
print("ok")
PYEOF
)"
if [ "$R" = "ok" ]; then ok "media-demote"; else bad "media-demote" "$R"; fi

# Clarifier escape hatch: overheard media dialogue (verbatim from the real
# incident) must come back {"noise": true}, never a command or question.
# LLM call — allow one retry for nondeterminism.
NOISY="Can you believe that? So many people have been on their own because of this, it's understood. So you can see the source of these, from the inner soul, the belief."
R="$(python3 "$CTL" clarify "$NOISY" 2>/dev/null)"
jq -e '.noise' <<<"$R" >/dev/null 2>&1 \
    || R="$(python3 "$CTL" clarify "$NOISY" 2>/dev/null)"
if jq -e '.noise' <<<"$R" >/dev/null 2>&1; then
    ok "clarify-noise"
else bad "clarify-noise" "$R"; fi

say "Memory system (working / long-term / archival)"
MEMPY="${REPO_DIR}/scripts/ignis_memory.py"
MEM_DIR="${IGNIS_AGENTS_DIR}/memory"
mkdir -p "${MEM_DIR}/archive"
NOW=$(date +%s)
cat > "${MEM_DIR}/long-term.json" <<EOF
{"entries": [{"id": 1, "created": ${NOW}, "updated": ${NOW},
 "text": "akhil's cat is named Biscuit", "importance": 4, "tier": "recent"}]}
EOF
printf '{"ts":%s,"user":"good morning ignis","ignis":"Good morning."}\n' "$NOW" \
    >> "${IGNIS_AGENTS_DIR}/context.jsonl"
R="$(python3 "$MEMPY" render 2>/dev/null)"
if grep -q "Biscuit" <<<"$R" && grep -q "good morning ignis" <<<"$R"; then
    ok "memory-render"
else bad "memory-render" "$(head -c 200 <<<"$R")"; fi

printf '{"ts":%s,"day":"2026-07-01","topic":"gpu driver fix","text":"ROCm 6.4.1 stopped the gfx1201 resets"}\n' \
    "$NOW" > "${MEM_DIR}/archive/facts.jsonl"
R="$(python3 "$MEMPY" recall "what stopped the gfx1201 resets" 2>/dev/null)"
grep -q "ROCm 6.4.1" <<<"$R" && ok "memory-recall" || bad "memory-recall" "$R"

# Eviction: overfill long-term with stale filler; compact (no LLM) must shed
# it to the archive, stay under budget, and keep the important fresh entry.
python3 - "$MEM_DIR" "$NOW" <<'PYEOF'
import json, sys
mem, now = sys.argv[1], int(sys.argv[2])
old = now - 90 * 86400
entries = [{"id": i, "created": old, "updated": old,
            "text": ("filler memory %d " % i) + "x" * 300,
            "importance": 1, "tier": "condensed"} for i in range(1, 15)]
entries.append({"id": 99, "created": now, "updated": now,
                "text": "akhil's cat is named Biscuit",
                "importance": 5, "tier": "recent"})
json.dump({"entries": entries}, open(mem + "/long-term.json", "w"))
PYEOF
python3 "$MEMPY" compact >/dev/null 2>&1
CH="$(python3 "$MEMPY" status 2>/dev/null | jq -r .long_term_chars)"
if [ "${CH:-99999}" -le 3500 ] \
    && grep -q "Biscuit" "${MEM_DIR}/long-term.json" \
    && grep -q "filler memory" "${MEM_DIR}/archive/facts.jsonl"; then
    ok "memory-evict"
else bad "memory-evict" "chars=${CH:-?}"; fi

# Dream revisions: update/drop applied conservatively, junk ignored,
# nothing destroyed (retired/superseded text lands in the facts ledger).
R="$(python3 - "$REPO_DIR" <<'PYEOF'
import sys, os
sys.path.insert(0, os.path.join(sys.argv[1], "scripts"))
import ignis_memory as m
entries = [
    {"id": 1, "created": 1, "updated": 1, "text": "akhil prefers tabs", "importance": 4, "tier": "recent"},
    {"id": 2, "created": 1, "updated": 1, "text": "obsolete fact", "importance": 3, "tier": "recent"},
    {"id": 3, "created": 1, "updated": 1, "text": "untouched", "importance": 3, "tier": "recent"},
]
applied = m.apply_revisions(entries, [
    {"id": 1, "action": "update", "text": "akhil prefers spaces", "importance": 5, "reason": "reversed today"},
    {"id": 2, "action": "drop", "reason": "no longer true"},
    {"id": 99, "action": "drop", "reason": "bad id must be ignored"},
    {"id": 3, "action": "explode", "reason": "bad action must be ignored"},
])
assert len(applied) == 2, applied
assert [e["id"] for e in entries] == [1, 3]
assert entries[0]["text"] == "akhil prefers spaces" and entries[0]["importance"] == 5
assert entries[1]["text"] == "untouched"
print("OK")
PYEOF
)"
if [ "$R" = "OK" ] && grep -q "retired memory" "${MEM_DIR}/archive/facts.jsonl" \
    && grep -q "superseded memory" "${MEM_DIR}/archive/facts.jsonl"; then
    ok "memory-revise"
else bad "memory-revise" "$R"; fi

say "Status report composition"
OUT="$(python3 "$CTL" handle "status report" 2>/dev/null)"
[ -n "${OUT// /}" ] && ok "status-compose" || bad "status-compose" "empty reply"

say "Greeting reflex (instant, no cloud)"
T0=$(date +%s)
OUT="$(python3 "$CTL" handle "thank you" 2>/dev/null)"
T1=$(date +%s)
if grep -qiE "of course|my pleasure|think nothing" <<<"$OUT" && [ $((T1 - T0)) -le 3 ]; then
    ok "greeting-reflex"
else bad "greeting-reflex" "out='$OUT' took $((T1 - T0))s"; fi

say "Mid-wait murmur"
MK="${IGNIS_AGENTS_DIR}/.murmur-test"
touch "$MK"
OUT="$(IGNIS_MURMUR_DELAYS=1 python3 "$CTL" murmur "$MK" 2>/dev/null)"
rm -f "$MK"
OUT2="$(IGNIS_MURMUR_DELAYS=1 python3 "$CTL" murmur "$MK" 2>/dev/null)"
if grep -qiE "still|bear with|moment|nearly|wait" <<<"$OUT" && [ -z "$OUT2" ]; then
    ok "murmur"
else bad "murmur" "fired='$OUT' silent='$OUT2'"; fi

say "Barge-in (queued speech discards after hush)"
DEBUG="${REPO_DIR}/.voice/speak-debug.log"
LOCKF="${REPO_DIR}/.voice/speak.lock"
( flock 9; sleep 3 ) 9>>"$LOCKF" &
HOLDER=$!
sleep 0.3
"${REPO_DIR}/agentspeak" --force --raw --source validation -- "barge test utterance" >/dev/null 2>&1 &
SPKR=$!
sleep 0.5
bash "${REPO_DIR}/scripts/hush.sh"
wait "$SPKR" 2>/dev/null
wait "$HOLDER" 2>/dev/null
if tail -3 "$DEBUG" 2>/dev/null | grep -q "discarded (barge-in)"; then
    ok "barge-in"
else bad "barge-in" "queued utterance was not discarded"; fi

say "Chat persona"
OUT="$(python3 "$CTL" handle "good evening ignis" 2>/dev/null)"
[ -n "${OUT// /}" ] && ok "chat-reply" || bad "chat-reply" "empty reply"

if [ "$QUICK" -eq 0 ]; then
    say "End-to-end dispatch (claude, real agent call)"
    OUT="$(python3 "$CTL" dispatch --agent claude --project tts-amd \
        --instruction "Reply with exactly the single word: pong" 2>/dev/null)"
    JID="$(grep -oi 'task [0-9]*' <<<"$OUT" | grep -o '[0-9]*' | head -1)"
    if [ -z "$JID" ]; then
        bad "dispatch-e2e" "no job id in: $OUT"
    else
        JF="${JOBS_DIR}/job-${JID}.json"
        ST=""
        for _ in $(seq 1 60); do
            ST="$(jq -r .status "$JF" 2>/dev/null)"
            [ "$ST" = "done" ] || [ "$ST" = "failed" ] && break
            sleep 3
        done
        if [ "$ST" = "done" ] && jq -r .last_message "$JF" | grep -qi "pong"; then
            ok "dispatch-e2e (job $JID)"
        else
            bad "dispatch-e2e" "status=$ST msg=$(jq -r '.last_message // .error // ""' "$JF" | head -c 120)"
        fi
        rm -f "$JF" "${JOBS_DIR}/job-${JID}.log"
    fi

    say "Nightly dream (cloud consolidation)"
    OLD=$((NOW - 14400))
    cat >> "${IGNIS_AGENTS_DIR}/context.jsonl" <<EOF
{"ts": ${OLD}, "user": "have claude add a dark mode toggle in the blog project", "ignis": "Very well. Tifa takes it - task 7."}
{"ts": ${OLD}, "event": "Tifa (task 7, claude on blog) finished: added the dark mode toggle"}
{"ts": ${OLD}, "user": "from now on always run the blog tests before finishing a task there", "ignis": "Noted."}
EOF
    R="$(python3 "$MEMPY" dream 2>/dev/null)"
    TODAY="$(date +%F)"
    if grep -q "Dream complete" <<<"$R" && [ -s "${MEM_DIR}/archive/${TODAY}.md" ] \
        && jq -e '.last_dream_ts' "${MEM_DIR}/state.json" >/dev/null 2>&1; then
        ok "dream-run"
    else bad "dream-run" "$(head -c 160 <<<"$R")"; fi
    # Rotation: the 4h-old records left the live context for the raw archive.
    if ! grep -q "dark mode toggle in the blog" "${IGNIS_AGENTS_DIR}/context.jsonl" \
        && grep -q "dark mode" "${MEM_DIR}"/archive/raw/context-*.jsonl 2>/dev/null; then
        ok "dream-rotate"
    else bad "dream-rotate" "old records still live or missing from archive"; fi

    # Cloud failure must fall back to the resident local model — a night
    # is only skipped if BOTH consolidators fail (added 2026-07-18).
    cat >> "${IGNIS_AGENTS_DIR}/context.jsonl" <<EOF
{"ts": ${NOW}, "user": "note that the fallback probe ran", "ignis": "Noted."}
{"ts": ${NOW}, "event": "fallback-probe (task 9, claude on blog) finished: ok"}
EOF
    R="$(IGNIS_DREAM_MODEL="bogus/no-such-model" IGNIS_DREAM_TIMEOUT=15 \
         IGNIS_DREAM_RETRIES=0 python3 "$MEMPY" dream 2>/dev/null)"
    if grep -q "Dream complete" <<<"$R" && grep -q "LOCAL model" <<<"$R"; then
        ok "dream-local-fallback"
    else bad "dream-local-fallback" "$(head -c 160 <<<"$R")"; fi

    say "STT daemon (real transcription + history append)"
    HIST="${REPO_DIR}/.voice/stt-history.jsonl"
    H_BEFORE="$(wc -l < "$HIST" 2>/dev/null || echo 0)"
    TXT="$("${REPO_DIR}/transcribe" "${REPO_DIR}/.voice/stt-test.wav" 2>/dev/null | tail -1)"
    H_AFTER="$(wc -l < "$HIST" 2>/dev/null || echo 0)"
    if grep -qi "voice pipeline" <<<"$TXT" && [ "$H_AFTER" -gt "$H_BEFORE" ] \
        && tail -1 "$HIST" | jq -e '.text and (.avg_logprob != null)' >/dev/null 2>&1; then
        ok "stt-daemon-history"
    else bad "stt-daemon-history" "txt='$(head -c 60 <<<"$TXT")' hist ${H_BEFORE}->${H_AFTER}"; fi

    say "Spoken reply (real speech, requires TTS stack)"
    BEFORE="$(wc -l < "$SPEAK_LOG" 2>/dev/null || echo 0)"
    OUT="$(env -u IGNIS_NO_SPEAK "${REPO_DIR}/ignis" --once "status report" 2>/dev/null)"
    AFTER="$(wc -l < "$SPEAK_LOG" 2>/dev/null || echo 0)"
    if [ -n "${OUT// /}" ] && [ "$AFTER" -gt "$BEFORE" ]; then
        ok "ignis-speaks"
    else bad "ignis-speaks" "out='$(head -c 80 <<<"$OUT")' log ${BEFORE}->${AFTER}"; fi
fi

echo
printf '\033[1mResult: %d passed, %d failed\033[0m\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
