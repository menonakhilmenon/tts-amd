#!/usr/bin/env bash
# Automated validation of the Ignis master controller.
#
#   scripts/validate-ignis.sh            full suite (dispatches real agent jobs)
#   scripts/validate-ignis.sh --quick    skip the slow agent round-trips
#
# Most checks run with IGNIS_NO_SPEAK=1; the final check exercises real speech.
set -uo pipefail

REPO_DIR="/home/akhil/tts-amd"
CTL="${REPO_DIR}/scripts/ignis-ctl.py"
SPEAK_LOG="${REPO_DIR}/.voice/agentspeak.log"
QUICK=0
[ "${1:-}" = "--quick" ] && QUICK=1

# ALL mutable controller state goes to a throwaway dir: test commands must
# never enter the live conversation history (a test's elevated command was
# once resurrected by the clarifier when the user said "yes, please proceed").
export IGNIS_AGENTS_DIR="$(mktemp -d /tmp/ignis-validate-XXXXXX)"
# And so does the machine-wide half — the registry, the privacy marks, the
# locks. Until 2026-08-07 these tests wrote `testkind ses-123` and a handful
# of `validate-*` records straight into the LIVE registry and deleted them
# again by hand; a test that died between the two left debris in the real
# panel. It also made the destructive cases below (prune, private-reap,
# 20-way concurrent upsert) impossible to write safely at all. The hooks
# inherit this through the environment, which is the whole reason
# agent-registry.sh reads it rather than taking a flag.
export IGNIS_REGISTRY_ROOT="${IGNIS_AGENTS_DIR}/registry-root"
REG_DIR="${IGNIS_REGISTRY_ROOT}/registry"
LOCK_DIR="${IGNIS_REGISTRY_ROOT}/locks"
RETIRED_DIR="${IGNIS_REGISTRY_ROOT}/retired"
BAD_DIR="${IGNIS_REGISTRY_ROOT}/registry-bad"
# The voice section transcribes for real and so may start the shared STT
# daemon, with this sandbox's env (IGNIS_NO_SPEAK=1); it then outlived the
# run (seen 2026-11-26). Stop it on exit if, and only if, this run started it.
STT_WAS="$(python3 "${REPO_DIR}/scripts/stt-daemon-pids.py")"
stop_own_stt() {
    [ -n "$STT_WAS" ] && return 0
    local pid
    for pid in $(python3 "${REPO_DIR}/scripts/stt-daemon-pids.py"); do
        kill "$pid" 2>/dev/null
    done
}
trap 'rm -rf "$IGNIS_AGENTS_DIR"; stop_own_stt' EXIT
# ...and sweep what a previous run could not remove. The EXIT trap cannot win
# this race and no trap could: `append_context` and `remember_status` both open
# their file through `os.makedirs(..., exist_ok=True)`, so a controller process
# that outlives this shell — a detached `ack` child spawned with
# `start_new_session=True`, or a `handle` still running when the
# suite is interrupted — RE-CREATES the directory seconds after `rm -rf`
# removed it. The debris is real and dated: the leftovers found on 2026-08-07
# each held one `context.jsonl` turn whose `user` field is "status report",
# which only `handle` writes. Sweeping at the start rather than chasing the
# race at the end costs nothing, cleans up after a run that was killed, and
# cannot touch a live one: no suite has ever taken an hour.
find /tmp -maxdepth 1 -name 'ignis-validate-*' -type d -mmin +60 \
     -exec rm -rf {} + 2>/dev/null || true
JOBS_DIR="${IGNIS_AGENTS_DIR}/jobs"
mkdir -p "$JOBS_DIR" "$REG_DIR"

PASS=0; FAIL=0
ok()   { PASS=$((PASS+1)); printf '  \033[32mPASS\033[0m %s\n' "$1"; }
bad()  { FAIL=$((FAIL+1)); printf '  \033[31mFAIL\033[0m %s — %s\n' "$1" "$2"; }
say()  { printf '\033[1m== %s\033[0m\n' "$1"; }

export IGNIS_NO_SPEAK=1
# No discovered projects: tests see only the projects they create.
export IGNIS_PROJECT_ROOTS=""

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

REG="${REPO_DIR}/scripts/agent-registry.sh"

# --- concurrent writes -----------------------------------------------------
# The regression this exists for: `upsert` was an unlocked read-modify-write
# into a FIXED "<record>.tmp". Twenty parallel writers against the old code
# landed 2 of 20 keys and printed a screenful of "mv: cannot stat" as they
# clobbered each other's temp file — which is also the ntfs3 concurrent-
# truncate pattern that has already lost two real sessions (the all-NUL
# .tmp files dated 2026-07-19 and 07-30).
for i in $(seq 1 20); do "$REG" upsert claude conc-1 "f${i}=v${i}" & done
wait
NKEYS="$(jq '[keys[] | select(startswith("f"))] | length' "${REG_DIR}/claude-conc-1.json" 2>/dev/null || echo 0)"
[ "$NKEYS" = "20" ] \
    && ok "registry-concurrent-upsert" \
    || bad "registry-concurrent-upsert" "only ${NKEYS}/20 keys survived"
jq -e . "${REG_DIR}/claude-conc-1.json" >/dev/null 2>&1 \
    && ok "registry-concurrent-valid-json" \
    || bad "registry-concurrent-valid-json" "record does not parse"

# The lock serialises, but NEVER at the cost of hanging a hook: upsert runs
# inside claude-stop-hook.sh on every agent turn, so on timeout it logs and
# writes anyway rather than blocking a Claude Code session.
( flock 9; sleep 3 ) 9>>"${LOCK_DIR}/claude-conc-1.lock" &
HOLDER=$!
sleep 0.3
T0=$(date +%s%N)
REG_LOCK_W=1 "$REG" upsert claude conc-1 "status=running"
ELAPSED=$(( ($(date +%s%N) - T0) / 1000000 ))
if [ "$ELAPSED" -lt 2500 ] \
    && [ "$(jq -r .status "${REG_DIR}/claude-conc-1.json")" = "running" ]; then
    ok "registry-lock-never-hangs"
else bad "registry-lock-never-hangs" "took ${ELAPSED}ms, status=$(jq -r .status "${REG_DIR}/claude-conc-1.json")"; fi
grep -q "lock timeout" "${IGNIS_REGISTRY_ROOT}/registry.log" 2>/dev/null \
    && ok "registry-lock-timeout-logged" \
    || bad "registry-lock-timeout-logged" "no lock timeout line in registry.log"
wait "$HOLDER" 2>/dev/null || true

# The ntfs3 rules, pinned so a future edit cannot quietly undo them. Comment
# lines are stripped first — the rules are about code, and the code carries
# a long explanation of the very pattern it must not use.
CODE="$(grep -v '^[[:space:]]*#' "$REG")"
grep -qE '\$\{[fr]\}\.tmp"' <<<"$CODE" \
    && bad "registry-tmp-unique" "a fixed <record>.tmp survives in the code" \
    || ok "registry-tmp-unique"
grep -qE '9>[^>]' <<<"$CODE" \
    && bad "registry-lock-append-only" "a truncating 9> lock redirect survives" \
    || ok "registry-lock-append-only"

# --- corruption ------------------------------------------------------------
# One unreadable record used to take the whole registry with it: `list` is
# `jq -s`, which is all-or-nothing, and its `|| echo '[]'` fallback made
# every consumer see an EMPTY machine. (NUL bytes happen to parse as
# whitespace; a truncated write is what actually triggers it.)
"$REG" upsert claude corrupt-neighbour "status=idle" "dir=/tmp"
printf '{"trunc":' > "${REG_DIR}/claude-corrupt.json"
[ "$("$REG" list | jq '[.[] | select(.session_id == "corrupt-neighbour")] | length')" = "1" ] \
    && ok "registry-list-survives-corruption" \
    || bad "registry-list-survives-corruption" "one bad record blanked the list"

INVALID="$(.venv/bin/python -c "
import sys; sys.path.insert(0, '${REPO_DIR}/scripts')
import ignis_agents; print(ignis_agents.snapshot()['invalid'])
" 2>/dev/null || echo 0)"
[ "${INVALID:-0}" -ge 1 ] \
    && ok "registry-corruption-counted" \
    || bad "registry-corruption-counted" "snapshot reported invalid=${INVALID}"

# prune QUARANTINES what will not parse. The old prune deleted it: `jq ...
# || echo 0` made an unreadable record look infinitely old, so the one file
# that could explain a corruption was always the first thing destroyed.
"$REG" prune
if [ ! -f "${REG_DIR}/claude-corrupt.json" ] && ls "${BAD_DIR}"/ >/dev/null 2>&1 \
    && [ "$(ls -1 "${BAD_DIR}" | wc -l)" -ge 1 ]; then
    ok "registry-corruption-quarantined"
else bad "registry-corruption-quarantined" "bad record not moved to registry-bad/"; fi

# Debris from a writer that died between jq and mv. Anything younger than an
# hour belongs to a writer that may still be running.
printf '\0\0\0' > "${REG_DIR}/claude-zz.json.999.tmp"
touch -d '2 hours ago' "${REG_DIR}/claude-zz.json.999.tmp"
printf '\0\0\0' > "${REG_DIR}/claude-zz.json.998.tmp"
"$REG" prune
if [ ! -f "${REG_DIR}/claude-zz.json.999.tmp" ] \
    && [ -f "${REG_DIR}/claude-zz.json.998.tmp" ]; then
    ok "registry-stray-tmp-reaped"
else bad "registry-stray-tmp-reaped" "old .tmp kept or fresh .tmp destroyed"; fi
rm -f "${REG_DIR}"/*.tmp

# --- sweep and prune -------------------------------------------------------
NOW="$(date +%s)"
"$REG" upsert claude sweep-old "status=idle" "dir=/tmp"
"$REG" upsert claude sweep-new "status=idle" "dir=/tmp"
OLDSTAMP=$(( NOW - 30*3600 ))
jq --argjson u "$OLDSTAMP" '.updated = $u' "${REG_DIR}/claude-sweep-old.json" \
    > "${REG_DIR}/x.tmp" && mv "${REG_DIR}/x.tmp" "${REG_DIR}/claude-sweep-old.json"
jq --argjson u "$(( NOW - 3*3600 ))" '.updated = $u' "${REG_DIR}/claude-sweep-new.json" \
    > "${REG_DIR}/y.tmp" && mv "${REG_DIR}/y.tmp" "${REG_DIR}/claude-sweep-new.json"
"$REG" sweep
if [ "$(jq -r .status "${REG_DIR}/claude-sweep-old.json")" = "ended" ] \
    && [ "$(jq -r .swept "${REG_DIR}/claude-sweep-old.json")" = "stale-idle" ] \
    && [ "$(jq -r .updated "${REG_DIR}/claude-sweep-old.json")" = "$OLDSTAMP" ]; then
    # updated is preserved on purpose: prune must still retire the record on
    # its ORIGINAL clock, not on the clock of the sweep that relabelled it.
    ok "registry-sweep-idle"
else bad "registry-sweep-idle" "$(cat "${REG_DIR}/claude-sweep-old.json")"; fi
[ "$(jq -r .status "${REG_DIR}/claude-sweep-new.json")" = "idle" ] \
    && ok "registry-sweep-spares-fresh" \
    || bad "registry-sweep-spares-fresh" "a 3h-old idle record was swept"

# prune RETIRES rather than deletes — the first prune this registry ever ran
# faced a 23-day backlog of 116 records, which is not a thing to delete on
# the strength of a cutoff nobody had ever exercised.
jq --argjson u "$(( NOW - 9*24*3600 ))" '.updated = $u' "${REG_DIR}/claude-sweep-old.json" \
    > "${REG_DIR}/z.tmp" && mv "${REG_DIR}/z.tmp" "${REG_DIR}/claude-sweep-old.json"
"$REG" prune
if [ ! -f "${REG_DIR}/claude-sweep-old.json" ] \
    && [ -f "${RETIRED_DIR}/claude-sweep-old.json" ]; then
    ok "registry-prune-retires"
else bad "registry-prune-retires" "expired record was not moved to retired/"; fi

# The scheduler actually calls it. This one assertion is what would have
# caught the real defect: `prune` existed, was correct, and had NEVER run,
# because opencode-health.sh only ever called `sweep`.
grep -q 'agent-registry.sh maintain' "${REPO_DIR}/scripts/opencode-health.sh" \
    && ok "registry-maintenance-scheduled" \
    || bad "registry-maintenance-scheduled" "nothing invokes agent-registry.sh maintain"

# And the live registry is in fact being maintained. A scheduler that dies
# silently fails here instead of rotting for three weeks.
STALE="$(find "${REPO_DIR}/.voice/agents/registry" -maxdepth 1 -name '*.json' -mtime +8 2>/dev/null | wc -l)"
[ "${STALE:-0}" -eq 0 ] \
    && ok "registry-no-ancient-records" \
    || bad "registry-no-ancient-records" "${STALE} live records older than the 7-day cutoff"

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

say "Private sessions (hands off)"
# Sandboxed via IGNIS_REGISTRY_ROOT since 2026-08-07 — these used to run
# against the live registry and privacy dir because nothing could redirect
# them. The cleanup below is kept anyway: it costs nothing and the block
# reads more honestly for saying what it owns.
PRIV_DIR="${IGNIS_REGISTRY_ROOT}/private"
INBOX_DIR="${IGNIS_REGISTRY_ROOT}/inbox"
PSID="validate-private"
priv_cleanup() {
    rm -f "${PRIV_DIR}/claude-${PSID}" "${REG_DIR}/claude-${PSID}.json" \
          "${INBOX_DIR}/claude-${PSID}.json" \
          "${PRIV_DIR}/claude-validate-privenv" \
          "${REG_DIR}/claude-validate-privenv.json"
}
priv_cleanup

"$REG" upsert claude "$PSID" "dir=/tmp/validate-private" "status=idle" \
    "last_message=said something" "last_reply=said something at length"
"$REG" private claude "$PSID" on
[ "$("$REG" private claude "$PSID")" = "1" ] \
    && ok "private-mark-set" || bad "private-mark-set" "mark not readable"

# Marking is retroactive: what the session said before the mark is scrubbed.
if [ "$(jq -r '.last_reply // "gone"' "${REG_DIR}/claude-${PSID}.json")" = "gone" ] \
    && [ "$(jq -r '.status // ""' "${REG_DIR}/claude-${PSID}.json")" = "idle" ]; then
    ok "private-scrubs-stored-text"
else bad "private-scrubs-stored-text" "$(cat "${REG_DIR}/claude-${PSID}.json")"; fi

# The Stop hook must neither store what it said nor speak it.
SPEAK_BEFORE="$(wc -l < "$SPEAK_LOG" 2>/dev/null || echo 0)"
printf '{"session_id":"%s","cwd":"/tmp/validate-private","last_assistant_message":"PRIVATE-CANARY-TEXT"}' "$PSID" \
    | VOICEMODE_TEST=1 bash "${REPO_DIR}/scripts/claude-stop-hook.sh" >/dev/null 2>&1
if ! jq -e '.last_message // .last_reply' "${REG_DIR}/claude-${PSID}.json" >/dev/null 2>&1; then
    ok "private-stop-hook-stores-no-text"
else bad "private-stop-hook-stores-no-text" "$(cat "${REG_DIR}/claude-${PSID}.json")"; fi
if ! tail -n +$((SPEAK_BEFORE + 1)) "$SPEAK_LOG" 2>/dev/null | grep -q "PRIVATE-CANARY-TEXT"; then
    ok "private-stop-hook-silent"
else bad "private-stop-hook-silent" "canary reached agentspeak"; fi

# A relay is refused, and — the part that matters — no inbox file is written
# and no OTHER session is quietly used instead.
R="$(python3 "$CTL" send "the claude session in validate-private" "do something" 2>/dev/null)"
if grep -qi "private" <<<"$R" && [ ! -e "${INBOX_DIR}/claude-${PSID}.json" ]; then
    ok "private-send-refused"
else bad "private-send-refused" "$R"; fi

R="$(python3 "$CTL" read "the claude session in validate-private" 2>/dev/null)"
grep -qi "private" <<<"$R" \
    && ok "private-read-refused" || bad "private-read-refused" "$R"

# Absent from the spoken report, present (and flagged) on the panel.
if ! python3 "$CTL" status-facts 2>/dev/null | grep -q "validate-private"; then
    ok "private-absent-from-status"
else bad "private-absent-from-status" "private session named in status facts"; fi

if .venv/bin/python -c "
import sys; sys.path.insert(0, '${REPO_DIR}/scripts')
import ignis_agents
rows = [r for r in ignis_agents.snapshot()['sessions'] if r['id'] == '${PSID}']
sys.exit(0 if rows and rows[0]['private'] and not rows[0]['last_message'] else 1)
" 2>/dev/null; then
    ok "private-shown-on-panel"
else bad "private-shown-on-panel" "row missing, unflagged, or still quoting"; fi

# A queued relay from before the mark is withdrawn, not delivered later.
mkdir -p "$INBOX_DIR"
printf '{"text":"stale instruction","ts":0}' > "${INBOX_DIR}/claude-${PSID}.json"
"$REG" private claude "$PSID" on
[ ! -e "${INBOX_DIR}/claude-${PSID}.json" ] \
    && ok "private-withdraws-queued-relay" \
    || bad "private-withdraws-queued-relay" "inbox file survived the mark"

# Launching with IGNIS_PRIVATE=1 marks the session from SessionStart.
printf '{"session_id":"validate-privenv","cwd":"/tmp","hook_event_name":"SessionStart"}' \
    | IGNIS_PRIVATE=1 bash "${REPO_DIR}/scripts/claude-session-hook.sh" >/dev/null 2>&1
[ "$("$REG" private claude validate-privenv)" = "1" ] \
    && ok "private-env-at-launch" || bad "private-env-at-launch" "IGNIS_PRIVATE=1 left no mark"

# The WRITER refuses the text fields, not just the hooks. Called directly,
# bypassing every hook-side check, which is the point: the mark is enforced
# in agent-registry.sh's upsert by an allowlist, so a field added next year
# is private-safe without anyone remembering to think about it.
"$REG" upsert claude "$PSID" "status=needs_input" "last_message=WRITER-CANARY" \
    "last_reply=WRITER-CANARY-2"
if [ "$(jq -r .status "${REG_DIR}/claude-${PSID}.json")" = "needs_input" ] \
    && ! grep -q "WRITER-CANARY" "${REG_DIR}/claude-${PSID}.json"; then
    ok "private-upsert-refuses-text"
else bad "private-upsert-refuses-text" "$(cat "${REG_DIR}/claude-${PSID}.json")"; fi

# The routing prompt is the widest thing Ignis says to a cloud model on an
# ordinary command — every project, every task, every session. It was the one
# reader never updated when private sessions landed (a2852f1), so a marked
# session's project name went out with every single utterance. Asserted on
# the PROMPT, not on a model's reply: a reply would be flaky and would not
# show what actually left the machine.
if ! python3 "$CTL" clarify-prompt "what is everyone doing" 2>/dev/null \
        | grep -q "validate-private"; then
    ok "clarify-omits-private"
else bad "clarify-omits-private" "private session named in the clarify prompt"; fi

# is_private answers about an act ON a session (quote it, speak about it,
# relay into it). A session it cannot NAME must therefore be treated as
# private: "we could not check" is not "the user did not ask".
if .venv/bin/python -c "
import sys; sys.path.insert(0, '${REPO_DIR}/scripts')
import ignis_agents as ia
sys.exit(0 if all([ia.is_private('', ''), ia.is_private('claude', None),
                   ia.is_private(None, 'abc')]) else 1)
" 2>/dev/null; then
    ok "private-fails-closed"
else bad "private-fails-closed" "an unnameable session was treated as public"; fi

# The marks were write-only: settable from inside a session, and readable
# from nowhere at all.
if "${REPO_DIR}/ignis" private list 2>/dev/null | grep -q "$PSID"; then
    ok "private-list"
else bad "private-list" "ignis private list does not name the marked session"; fi

# Reaping a mark is the worst thing this could get wrong — a mark dropped a
# moment early turns a session the user asked Ignis to leave alone back into
# one he speaks for. Two independent clocks must agree: no record ANYWHERE,
# and the mark itself past its own horizon. The negative cases matter more
# than the positive one.
PRIV_KEEP_D=0 "$REG" private-reap
[ -e "${PRIV_DIR}/claude-${PSID}" ] \
    && ok "private-reap-spares-live" \
    || bad "private-reap-spares-live" "mark reaped while its record still exists"
"$REG" retire claude "$PSID"
PRIV_KEEP_D=0 "$REG" private-reap
[ -e "${PRIV_DIR}/claude-${PSID}" ] \
    && ok "private-reap-spares-retired" \
    || bad "private-reap-spares-retired" "mark reaped while its record sat in retired/"
rm -f "${RETIRED_DIR}/claude-${PSID}.json"
touch -d '1 hour ago' "${PRIV_DIR}/claude-${PSID}"
PRIV_KEEP_D=0 "$REG" private-reap
[ ! -e "${PRIV_DIR}/claude-${PSID}" ] \
    && ok "private-reap-retires-orphan" \
    || bad "private-reap-retires-orphan" "orphaned mark survived its own horizon"

# And it is reversible.
"$REG" upsert claude "$PSID" "status=idle" "dir=/tmp/validate-private"
"$REG" private claude "$PSID" on
"$REG" private claude "$PSID" off
[ -z "$("$REG" private claude "$PSID")" ] \
    && ok "private-mark-cleared" || bad "private-mark-cleared" "mark survived off"
priv_cleanup

# `job-stop` was here until Phase 5: fixture job 9999 over a real `setsid
# sleep`, `stop-job 9999`, assert the process group is dead and the record
# says `stopped`. `stop-job-fuzzy-still-guesses` below does all of that — same
# verb, same real pid, same two assertions — and adds the property this one
# could not have: it calls `stop-job 9987` with no task 9987 on record, so it
# pins that the SPOKEN verb still falls through to the highest-scoring job.
# The deleted test looked like it proved the resolver matches an exact id, and
# did not: with one job on disk the fuzzy fallback returns the same job, so
# every assertion in it passed for either reason. `op-exact-id-no-fallback` is
# what proves the exact route refuses instead, and it runs in the same block.

say "Conversation focus resolves vague targets"
NOW=$(date +%s)
printf '{"id":9997,"agent":"claude","project":"older","dir":"/tmp","prompt":"x","status":"done","started":%s,"updated":%s}' "$NOW" "$NOW" > "${JOBS_DIR}/job-9997.json"
printf '{"id":9998,"agent":"claude","project":"newer","dir":"/tmp","prompt":"y","status":"done","started":%s,"updated":%s}' "$NOW" "$NOW" > "${JOBS_DIR}/job-9998.json"
printf '{"job_id":9997,"ts":%s}' "$NOW" > "${IGNIS_AGENTS_DIR}/focus.json"
R="$(python3 "$CTL" resolve 2>/dev/null)"
[ "$(jq -r .job_id <<<"$R")" = "9997" ] \
    && ok "focus-resolution" || bad "focus-resolution" "$R (expected focused 9997 over newer 9998)"
rm -f "${JOBS_DIR}/job-9997.json" "${JOBS_DIR}/job-9998.json" "${IGNIS_AGENTS_DIR}/focus.json"

# The armed-confirmation store is `<agents-dir>/confirm/<id>.json`, one file
# per record, and since Phase 3b it is the ONLY one — `pending.json`,
# `set_pending`, `pending_token`, `do_confirm_id` and `_confirm_undo` went
# together with the page's `{"t":"confirm"}` button that read them.
armed_path() { ls -t "${IGNIS_AGENTS_DIR}/confirm/"*.json 2>/dev/null | head -1; }
armed_id()   { jq -r .id "$(armed_path)" 2>/dev/null; }
armed_op()   { jq -r .op "$(armed_path)" 2>/dev/null; }
armed_n()    { ls "${IGNIS_AGENTS_DIR}/confirm/"*.json 2>/dev/null | wc -l; }

say "Elevated dispatch requires confirmation"
OUT="$(python3 "$CTL" handle "have claude delete stale branches in tts amd with full permissions" 2>/dev/null)"
PJ="$(ls -t "$JOBS_DIR"/job-*.json 2>/dev/null | head -1)"
if grep -qi "full permissions" <<<"$OUT" && [ -n "$PJ" ] \
    && [ "$(jq -r .status "$PJ")" = "pending" ] && [ "$(jq -r .perm "$PJ")" = "edits" ]; then
    ok "elevated-pending"
else bad "elevated-pending" "$OUT"; fi
rm -f "$PJ" "${PJ%.json}.log"
rm -rf "${IGNIS_AGENTS_DIR}/confirm"

# Expire the armed record and check the token-keyed path refuses it (it never
# runs). Even holding the correct token, a lapsed window is dead — and
# `expired` is deliberately NOT `nothing_pending`: it tells the person holding
# the button to say it again, which "nothing was armed" does not (§3.5). The
# id is left alone; take() compares the record's own id field and does not
# re-derive it, so only the window moves.
#
# Armed through the op rather than through `handle`, so the arguments a redeem
# must re-send byte for byte are known here rather than reconstructed from a
# routed sentence — a mismatch would answer `mismatch` and the assertion would
# pass for the wrong reason.
LDIR="$(mktemp -d /tmp/ignis-validate-lapse-XXXXXX)"
LAPSE_ARGS="$(jq -nc --arg d "$LDIR" '{agent:"claude", project_dir:$d,
              instruction:"noop, never runs", elevated:true}')"
python3 "$CTL" op job.dispatch --json "$LAPSE_ARGS" >/dev/null 2>&1
LJ="$(ls -t "$JOBS_DIR"/job-*.json 2>/dev/null | head -1)"
PID_TOK="$(armed_id)"
PID_REC="$(armed_path)"
jq '.expires = 1' "$PID_REC" > "${PID_REC}.tmp" && mv "${PID_REC}.tmp" "$PID_REC"
OUT="$(python3 "$CTL" op job.dispatch --json "$LAPSE_ARGS" --confirm "$PID_TOK" 2>/dev/null)"
if [ "$(jq -r .error.code <<<"$OUT")" = "expired" ] \
    && [ "$(jq -r .status "$LJ")" = "pending" ] && [ "$(jq -r .perm "$LJ")" = "edits" ]; then
    ok "confirm-lapse"
else bad "confirm-lapse" "$OUT (id=$PID_TOK)"; fi
rm -rf "$LDIR" "${IGNIS_AGENTS_DIR}/confirm"
rm -f "${JOBS_DIR}"/job-*.json "${JOBS_DIR}"/job-*.log

# ---------------------------------------------------------------------------
# Confirmation is BUTTON ONLY (2026-08-07). These tests are the inversion of
# the old `confirm-conf-gate`: that one asserted a *threshold* on spoken
# confirmation (a TV "go ahead" below -0.6 was ignored, above it was honoured
# — 2026-07-21, after a media line inside the 120s window could elevate a job
# to bypassPermissions). The threshold only narrowed the hole. These assert
# the hole is closed: no utterance, at ANY confidence, clears an armed
# action, while re-running the op WITH its token still does.
#
# Since Phase 3b there is one store and one redeem route. A click is
# `{"t":"op", …, "confirm": <token>}` from the page and `op <name> --confirm
# <id>` here, and both land on the same `execute()` branch — the only one
# that hands an op body the record's `captured` blob, which is the only thing
# that can write perm:"full" (§5.4).
#
# The elevation half is deliberately never allowed to SUCCEED here — a real
# redeem spawns a coding agent with full permissions. The executing path is
# proved on the undo flow below, which touches only a throwaway git repo.
say "Confirmation is button-only (voice cannot clear an armed action)"
rm -rf "${IGNIS_AGENTS_DIR}/confirm"
EDIR="$(mktemp -d /tmp/ignis-validate-elev-XXXXXX)"
ELEV_ARGS="$(jq -nc --arg d "$EDIR" '{agent:"claude", project_dir:$d,
             instruction:"noop, never runs", elevated:true}')"
arm_elev() {
    rm -rf "${IGNIS_AGENTS_DIR}/confirm"
    rm -f "${JOBS_DIR}"/job-*.json
    python3 "$CTL" op job.dispatch --json "$ELEV_ARGS" >/dev/null 2>&1
    EJ="$(ls -t "$JOBS_DIR"/job-*.json 2>/dev/null | head -1)"
}
# Nothing may have survived from the elevation still armed: the record must
# still be on disk for the button, and the reserved task must still be
# `pending` with `edits` — never `starting`, never `full`.
survived_elev() {
    [ "$(armed_n)" -eq 1 ] && [ "$(armed_op)" = "job.dispatch" ] \
        && [ "$(jq -r .status "$EJ")" = "pending" ] \
        && [ "$(jq -r .perm "$EJ")" = "edits" ]
}

# 1. The bare word, at clean confidence — the case the old gate let through.
arm_elev
OUT="$(IGNIS_STT_CONF=-0.20 python3 "$CTL" handle "confirm" 2>/dev/null)"
if survived_elev && grep -qi "button" <<<"$OUT" \
    && ! grep -qiE "proceeds with full permissions|^Confirmed" <<<"$OUT"; then
    ok "confirm-voice-refused"
else bad "confirm-voice-refused" "out=${OUT:-<empty>} armed=$(armed_n) job=$(jq -r .status "$EJ")/$(jq -r .perm "$EJ")"; fi

# 2. The overheard-media shape at low confidence: still refused, and the
#    armed request must survive it untouched (a stray utterance must not
#    consume the window the button still needs).
arm_elev
OUT="$(IGNIS_STT_CONF=-0.85 python3 "$CTL" handle "go ahead" 2>/dev/null)"
if survived_elev && ! grep -qiE "proceeds with full permissions|^Confirmed" <<<"$OUT"; then
    ok "confirm-voice-refused-lowconf"
else bad "confirm-voice-refused-lowconf" "out=${OUT:-<empty>} armed=$(armed_n) job=$(jq -r .status "$EJ")/$(jq -r .perm "$EJ")"; fi

# 3. The click path validates its token: one that names nothing on disk is
#    refused and leaves the armed request alone for its own click. Refused
#    WITHOUT consuming is the property — a stale click must not disarm a
#    confirmation the user is still holding (§3.5).
arm_elev
OUT="$(python3 "$CTL" op job.dispatch --json "$ELEV_ARGS" \
        --confirm "job.dispatch:0000000000000000" 2>/dev/null)"
if survived_elev && [ "$(jq -r .error.code <<<"$OUT")" = "nothing_pending" ]; then
    ok "confirm-token-rejects-stale"
else bad "confirm-token-rejects-stale" "out=${OUT:-<empty>} armed=$(armed_n)"; fi

# 4. A token that IS armed but names a different request is a `mismatch`, not
#    a redemption — and also does not consume. This is what closes the door
#    the legacy singleton left open: it was keyed on job id and expiry alone,
#    so it could not tell two requests about the same task apart.
OUT="$(python3 "$CTL" op job.undo --json '{"job_id":424242}' \
        --confirm "$(armed_id)" 2>/dev/null)"
if survived_elev && [ "$(jq -r .error.code <<<"$OUT")" = "mismatch" ]; then
    ok "confirm-token-bound-to-its-op"
else bad "confirm-token-bound-to-its-op" "out=${OUT:-<empty>} armed=$(armed_n)"; fi

# 5. There is no route that redeems "whatever is pending". `confirm.redeem`
#    is the only verb that takes an id alone, and an empty one is a schema
#    violation before anything is read.
OUT="$(python3 "$CTL" op confirm.redeem --json '{"id":""}' 2>/dev/null)"
if survived_elev && [ "$(jq -r .error.code <<<"$OUT")" = "bad_args" ]; then
    ok "confirm-refuses-an-empty-id"
else bad "confirm-refuses-an-empty-id" "out=${OUT:-<empty>} armed=$(armed_n)"; fi

# 6. The controller arms it and the SERVER renders the button, in a different
#    process on a different python. They must agree about which record is
#    armed and what it says. Until Phase 3b they each derived the token by
#    hand from a shared file and `pending-id-agrees` existed to catch the two
#    drifting (§6, drift #24); now there is one derivation and the server
#    reads the record, so what is worth asserting is that it can SEE it —
#    with the id, the op and the args a redeem has to send back verbatim.
arm_elev
CARD="$("${REPO_DIR}/.venv/bin/python" - "$REPO_DIR" <<'PYEOF'
import importlib.util, json, os, sys
spec = importlib.util.spec_from_file_location(
    "ignis_web", os.path.join(sys.argv[1], "scripts", "ignis-web.py"))
web = importlib.util.module_from_spec(spec)
spec.loader.exec_module(web)
cards = web.pending_cards()
print(json.dumps(cards[0] if cards else {}))
PYEOF
)"
if [ "$(jq -r .id <<<"$CARD")" = "$(armed_id)" ] \
    && [ "$(jq -r .op <<<"$CARD")" = "job.dispatch" ] \
    && [ "$(jq -r .kind <<<"$CARD")" = "elevation" ] \
    && [ "$(jq -r '.args.elevated' <<<"$CARD")" = "true" ] \
    && [ "$(jq -r '.summary.job_id' <<<"$CARD")" != "null" ]; then
    ok "pending-card-matches-the-record"
else bad "pending-card-matches-the-record" "card=${CARD} armed=$(armed_id)"; fi

# 7. ...and a confirmation the UI armed for itself is NOT a card: the control
#    that armed it asks in place, and a second button for one single-use
#    token is a button that always loses (docs/web-protocol.md §3.5).
rm -rf "${IGNIS_AGENTS_DIR}/confirm"
python3 "$CTL" op job.dispatch --json "$ELEV_ARGS" --caller ui >/dev/null 2>&1
N_CARDS="$("${REPO_DIR}/.venv/bin/python" - "$REPO_DIR" <<'PYEOF'
import importlib.util, os, sys
spec = importlib.util.spec_from_file_location(
    "ignis_web", os.path.join(sys.argv[1], "scripts", "ignis-web.py"))
web = importlib.util.module_from_spec(spec)
spec.loader.exec_module(web)
print(len(web.pending_cards()))
PYEOF
)"
if [ "$(armed_n)" -eq 1 ] && [ "$N_CARDS" = "0" ]; then
    ok "ui-armed-confirmation-is-not-a-card"
else bad "ui-armed-confirmation-is-not-a-card" "armed=$(armed_n) cards=${N_CARDS}"; fi

# 8. The store the page redeems through is the ONLY one. A `pending.json`
#    reappearing means somebody re-added the singleton, and the two would
#    start drifting again the same week.
if [ ! -e "${IGNIS_AGENTS_DIR}/pending.json" ]; then
    ok "no-legacy-pending-singleton"
else bad "no-legacy-pending-singleton" "$(cat "${IGNIS_AGENTS_DIR}/pending.json")"; fi

rm -rf "$EDIR" "${IGNIS_AGENTS_DIR}/confirm"
rm -f "${JOBS_DIR}"/job-*.json "${JOBS_DIR}"/job-*.log "${IGNIS_AGENTS_DIR}/focus.json"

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
rm -rf "${IGNIS_AGENTS_DIR}/confirm"
OUT="$(python3 "$CTL" undo "task 9994" 2>/dev/null)"
# The record carries the untracked list it will delete, CAPTURED at arm time —
# a redeem that re-scanned the tree would eat a file created while deciding,
# which is the one mistake an undo cannot apologise for (§2.11).
if grep -q "2 files" <<<"$OUT" && grep -qi "confirm" <<<"$OUT" \
    && [ "$(armed_op)" = "job.undo" ] \
    && [ "$(jq -r '.captured.untracked[0]' "$(armed_path)")" = "newfile.txt" ]; then
    ok "undo-pending"
else bad "undo-pending" "$OUT armed=$(armed_op)"; fi
# Voice arms an undo but cannot fire it either — same rule as elevation, and
# the destructive half is the one that matters most here. Nothing may be
# restored and the pending record must survive for the button.
OUT="$(python3 "$CTL" handle "confirm" 2>/dev/null)"
if grep -qi "button" <<<"$OUT" \
    && [ "$(cat "$UDIR/greeting.txt")" = "vandalized" ] \
    && [ -f "$UDIR/newfile.txt" ] \
    && [ "$(armed_op)" = "job.undo" ]; then
    ok "undo-voice-refused"
else bad "undo-voice-refused" "$OUT greeting=$(cat "$UDIR/greeting.txt" 2>/dev/null)"; fi
# A file created DURING the window survives: the redeem deletes exactly the
# list captured when the question was put, never a blind `git clean`.
echo mine > "$UDIR/while-deciding.txt"
# The click. Re-running the armed op WITH its token is the only executing
# route, and it is the same one `{"t":"op", …, "confirm": …}` takes from the
# page. This is the one place that path is exercised end to end, and it
# touches nothing but the throwaway repo above.
UNDO_ID="$(armed_id)"
OUT="$(python3 "$CTL" op job.undo --json '{"job_id":9994}' --confirm "$UNDO_ID" 2>/dev/null)"
if [ "$(jq -r .ok <<<"$OUT")" = "true" ] \
    && [ "$(jq -r .data.now <<<"$OUT")" = "undone" ] \
    && [ "$(cat "$UDIR/greeting.txt")" = "hello" ] \
    && [ ! -f "$UDIR/newfile.txt" ] \
    && [ -f "$UDIR/while-deciding.txt" ] \
    && [ "$(jq -r .status "${JOBS_DIR}/job-9994.json")" = "undone" ]; then
    ok "undo-executes-by-id"
else bad "undo-executes-by-id" "$OUT (id=$UNDO_ID) greeting=$(cat "$UDIR/greeting.txt" 2>/dev/null) kept=$( [ -f "$UDIR/while-deciding.txt" ] && echo yes || echo LOST)"; fi
# Committed work is refused — voice never reverts commits.
echo again > "$UDIR/greeting.txt"
git -C "$UDIR" add -A && git -C "$UDIR" -c user.email=t@t -c user.name=t commit -qm more
OUT="$(python3 "$CTL" undo "task 9994" 2>/dev/null)"
if grep -qi "commit" <<<"$OUT" && grep -qi "hands" <<<"$OUT"; then
    ok "undo-refuses-commits"
else bad "undo-refuses-commits" "$OUT"; fi
rm -rf "$UDIR" "${JOBS_DIR}/job-9994.json" "${IGNIS_AGENTS_DIR}/focus.json" \
       "${IGNIS_AGENTS_DIR}/confirm"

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

# ---------------------------------------------------------------------------
# The command layer, asserted on ENVELOPES rather than on prose
# (docs/command-protocol.md §4.1). Every assertion above this line reads a
# sentence Ignis would say, which is the only surface that existed; a
# sentence is rewritten every time someone improves the phrasing, so the
# tests that watch the dangerous behaviour have been pinned to the most
# volatile thing in the file. These read `error.code` and the structured
# fields, which change only when the contract does.
#
# All of it is sandboxed by the IGNIS_AGENTS_DIR / IGNIS_REGISTRY_ROOT
# exports at the top: the confirm store, the job records, the registry and
# the inbox are all inside the throwaway dir, and nothing below dispatches a
# real agent or touches a real project.
say "Command layer (op / ops / plan)"
# Start from a clean confirm store and no job records. `do_undo` and the
# elevated `do_dispatch` above arm records with a live 120 s TTL, and a
# refused redeem deliberately does not consume one — so leftovers would be
# sitting here and the "exactly one record is armed" assertions below would
# be counting them.
CONF_DIR="${IGNIS_AGENTS_DIR}/confirm"
rm -rf "$CONF_DIR"
rm -f "${JOBS_DIR}"/job-*.json "${JOBS_DIR}"/job-*.log \
      "${IGNIS_AGENTS_DIR}/focus.json"

# THE ONE THAT MATTERS. `confirm.redeem` is voice=False, and the router's
# catalogue is GENERATED from the registry with the caller as the filter — so
# the model is never told the op exists and cannot emit its name. Phase 1c
# proved the filter works and nothing pinned it; a `voice=True` typo would
# otherwise put a bypassPermissions redeem back within reach of an overheard
# "go ahead", which is the exact hole 2026-08-07 welded shut (§3.4).
V="$(python3 "$CTL" ops --for=voice 2>/dev/null)"
U="$(python3 "$CTL" ops --for=ui 2>/dev/null)"
if [ "$(jq -r 'has("confirm.redeem")' <<<"$V")" = "false" ] \
    && [ "$(jq -r 'has("confirm.redeem")' <<<"$U")" = "true" ] \
    && [ "$(jq -r '.["job.undo"].callers | index("voice") != null' <<<"$V")" = "true" ]; then
    # job.undo IS in the voice view on purpose: voice may ARM the two-step,
    # and only a click may fire it. A filter that hid it would break the
    # feature; a filter that showed confirm.redeem would break the machine.
    ok "ops-voice-omits-redeem"
else bad "ops-voice-omits-redeem" "voice=$(jq -c 'keys' <<<"$V")"; fi

# Every declared schema survives the trip through catalog() unchanged, every
# declared type is one the dispatcher can actually coerce, and every declared
# argument is a parameter the body can receive. A catalogue entry a caller
# obeys and still gets `bad_args` for is worse than no catalogue.
R="$(python3 - "$REPO_DIR" 2>&1 <<'PYEOF'
import json, os, sys
sys.path.insert(0, os.path.join(sys.argv[1], "scripts"))
import ignis_ops as ops

cat = ops.catalog()
assert set(cat) == set(ops.REGISTRY), "catalogue is not the registry"
# docs/command-protocol.md §2 lists twenty-four (the brain's four, §8, came
# 2026-11-28). A new op is a change to that document first, so this fails
# on purpose rather than letting the doc rot.
assert len(cat) == 24, "%d ops, the contract says 24" % len(cat)
assert json.loads(json.dumps(cat, sort_keys=True)) == cat, "no JSON round-trip"
COERCIBLE = {"integer", "boolean", "string", "session", "path",
             "object", "array"}
for name, spec in ops.REGISTRY.items():
    entry = cat[name]
    assert entry["args"] == spec.args, name
    assert entry["confirm"] in ("none", "token"), name
    # ttl is required iff confirm == "token" (§1.4).
    assert (entry["ttl"] is not None) == (entry["confirm"] == "token"), name
    assert entry["callers"], "%s may be invoked by nobody" % name
    code = spec.fn.__code__
    takes = code.co_varnames[:code.co_argcount]
    for key, a in spec.args.items():
        t = a.get("type", "string")
        assert t in COERCIBLE, "%s.%s declares type %r" % (name, key, t)
        assert key in takes, "%s declares %s, its body cannot take it" \
            % (name, key)
        assert not (a.get("required") and "default" in a), \
            "%s.%s is required AND defaulted" % (name, key)
for c in ops.CALLERS:
    view = ops.catalog(c)
    want = {n for n, s in ops.REGISTRY.items() if getattr(s, c)}
    assert set(view) == want, "%s view is %s" % (c, sorted(set(view) ^ want))
print("ok")
PYEOF
)"
if [ "$R" = "ok" ]; then ok "ops-catalog-roundtrips"; else bad "ops-catalog-roundtrips" "$R"; fi

# Exit status carries the outcome, so a caller need not parse prose to learn
# whether anything happened: 0 ok, 2 refused, 1 usage. And `op` prints the
# envelope even on a refusal — an empty stdout with a non-zero exit cannot
# tell "refused" from "crashed", which is the specific improvement over
# asserting on sentences (§4.1).
E_OK=0; E_REFUSED=0; E_USAGE=0; E_UNKNOWN=0
OUT="$(python3 "$CTL" op status.facts 2>/dev/null)"; E_OK=$?
OUT2="$(python3 "$CTL" op job.stop --json '{"job_id":424242}' 2>/dev/null)"; E_REFUSED=$?
python3 "$CTL" op job.stop --json 'not json at all' >/dev/null 2>&1; E_USAGE=$?
OUT4="$(python3 "$CTL" op no.such.op 2>/dev/null)"; E_UNKNOWN=$?
if [ "$E_OK" = 0 ] && [ "$E_REFUSED" = 2 ] && [ "$E_USAGE" = 1 ] \
    && [ "$E_UNKNOWN" = 2 ] \
    && [ "$(jq -r .ok <<<"$OUT")" = "true" ] \
    && [ "$(jq -r .error.code <<<"$OUT2")" = "no_such_job" ] \
    && [ "$(jq -r .error.code <<<"$OUT4")" = "bad_args" ]; then
    ok "op-exit-status"
else bad "op-exit-status" "ok=$E_OK refused=$E_REFUSED usage=$E_USAGE unknown=$E_UNKNOWN"; fi

# "One line of JSON on stdout, nothing else." Ops never print and never
# speak; the CLI prints exactly the envelope, so a shell caller can pipe it
# straight into jq without stripping a banner off the front.
if [ "$(wc -l <<<"$OUT")" = "1" ] && jq -e . <<<"$OUT" >/dev/null 2>&1 \
    && [ "$(wc -l <<<"$OUT2")" = "1" ] && jq -e . <<<"$OUT2" >/dev/null 2>&1; then
    ok "op-prints-one-json-line"
else bad "op-prints-one-json-line" "$(head -c 120 <<<"$OUT")"; fi

# NEVER A PLAUSIBLE TARGET. An unknown exact id is `no_such_job` and the op
# stops — while the FUZZY verb beside it still falls through to whichever job
# scores highest, which is right for a spoken "stop the clock task" and
# catastrophic for a button labelled "stop task 9987" (§5.3, drift #1). Both
# halves are asserted, because the contrast IS the guarantee: this phase adds
# the exact route and changes nothing about the spoken one.
setsid sleep 300 &
SLPID=$!
NOW=$(date +%s)
cat > "${JOBS_DIR}/job-9989.json" <<EOF
{"id": 9989, "agent": "claude", "project": "validate-ops", "dir": "/tmp",
 "prompt": "fake", "status": "running", "pid": ${SLPID},
 "started": ${NOW}, "updated": ${NOW}}
EOF
OUT="$(python3 "$CTL" op job.stop --json '{"job_id":9987}' 2>/dev/null)"; E=$?
if [ "$E" = 2 ] && [ "$(jq -r .error.code <<<"$OUT")" = "no_such_job" ] \
    && [ "$(jq -r .error.job_id <<<"$OUT")" = "9987" ] \
    && kill -0 "$SLPID" 2>/dev/null \
    && [ "$(jq -r .status "${JOBS_DIR}/job-9989.json")" = "running" ]; then
    ok "op-exact-id-no-fallback"
else bad "op-exact-id-no-fallback" "$OUT (9989 is $(jq -r .status "${JOBS_DIR}/job-9989.json"))"; fi
# ...and the spoken verb, unchanged, still guesses its way to 9989.
OUT="$(python3 "$CTL" stop-job 9987 2>/dev/null)"
sleep 1
if ! kill -0 "$SLPID" 2>/dev/null \
    && [ "$(jq -r .status "${JOBS_DIR}/job-9989.json")" = "stopped" ]; then
    ok "stop-job-fuzzy-still-guesses"
else bad "stop-job-fuzzy-still-guesses" "$OUT"; fi
kill "$SLPID" 2>/dev/null; wait "$SLPID" 2>/dev/null
rm -f "${JOBS_DIR}/job-9989.json"

# A confirm="token" op ARMS and does not act. `session.dismiss` is the safe
# one to prove it on: the record moves to retired/ and is never deleted, and
# the session's next hook would write it straight back.
OSID="validate-op-confirm"
"$REG" upsert testkind "$OSID" "dir=/tmp" "status=idle" >/dev/null 2>&1
OUT="$(python3 "$CTL" op session.dismiss \
       --arg session.kind=testkind --arg "session.id=${OSID}" 2>/dev/null)"
OTOK="$(jq -r '.confirm.id // ""' <<<"$OUT")"
if [ "$(jq -r .error.code <<<"$OUT")" = "needs_confirm" ] \
    && [ -n "$OTOK" ] && [ "$(jq -r .confirm.ttl <<<"$OUT")" = "20" ] \
    && [ -f "${REG_DIR}/testkind-${OSID}.json" ] \
    && [ "$(ls -1 "$CONF_DIR" 2>/dev/null | wc -l)" = "1" ]; then
    ok "op-arms-rather-than-executes"
else bad "op-arms-rather-than-executes" "$OUT"; fi

# A MISMATCHED TOKEN REFUSES WITHOUT CONSUMING. Popping the record first and
# validating afterwards is the obvious shape and it is wrong: one malformed
# message would silently disarm a confirmation the user is holding, and their
# next — correct — click would come back "expired" with nothing having
# happened and no way to tell why (§3.5). The token above is armed for
# `session.dismiss`; offering it to `session.private` must bounce off and
# leave the record exactly where it was.
OUT="$(python3 "$CTL" op session.private --arg session.kind=testkind \
       --arg "session.id=${OSID}" --arg on=false --confirm "$OTOK" 2>/dev/null)"
if [ "$(jq -r .error.code <<<"$OUT")" = "mismatch" ] \
    && [ "$(jq -r .error.armed_for <<<"$OUT")" = "session.dismiss" ] \
    && [ "$(ls -1 "$CONF_DIR" 2>/dev/null | wc -l)" = "1" ] \
    && [ -f "${REG_DIR}/testkind-${OSID}.json" ]; then
    ok "op-mismatch-does-not-consume"
else bad "op-mismatch-does-not-consume" "$OUT (records: $(ls -1 "$CONF_DIR" 2>/dev/null | wc -l))"; fi

# ...and the record the mismatch left alone still redeems, through
# `confirm.redeem` — which until now had no caller at all in the whole
# machine. It does not re-implement the redeem: it reads the record to learn
# which op was armed and delegates to execute() with the token, so there is
# one consume and one expiry check (§2.20). Consumed on success, so a replay
# is `nothing_pending`.
OUT="$(python3 "$CTL" op confirm.redeem --arg "id=${OTOK}" 2>/dev/null)"; E=$?
OUT2="$(python3 "$CTL" op confirm.redeem --arg "id=${OTOK}" 2>/dev/null)"
if [ "$E" = 0 ] && [ "$(jq -r .data.op <<<"$OUT")" = "session.dismiss" ] \
    && [ "$(jq -r .data.retired <<<"$OUT")" = "true" ] \
    && [ ! -f "${REG_DIR}/testkind-${OSID}.json" ] \
    && [ -f "${RETIRED_DIR}/testkind-${OSID}.json" ] \
    && [ "$(jq -r .error.code <<<"$OUT2")" = "nothing_pending" ]; then
    ok "op-redeem-executes-once"
else bad "op-redeem-executes-once" "$OUT / replay $OUT2"; fi
rm -f "${RETIRED_DIR}/testkind-${OSID}.json"

# Voice may not reach the redeem, from the CLI either: the caller flags are
# checked by execute() from the same declaration `catalog()` filters on, so
# the guarantee holds even for a caller that never read the catalogue. Two
# locks, one declaration.
OUT="$(python3 "$CTL" op confirm.redeem --caller voice --arg id=whatever 2>/dev/null)"
if [ "$(jq -r .error.code <<<"$OUT")" = "bad_args" ] \
    && grep -qi "voice" <<<"$(jq -r .error.message <<<"$OUT")"; then
    ok "op-refuses-voice-redeem"
else bad "op-refuses-voice-redeem" "$OUT"; fi

# Drift #11, closed. `ignis-ctl.py dispatch` parses `--elevated` into opts and
# has never read it, so the CLI could not arm an elevation at all — the one
# path a test of the confirm flow wants. The op can, and arming reserves the
# task exactly as the spoken path does: a real job-N.json, `pending`, `edits`,
# on the board while the user decides, and NO process spawned. It is never
# redeemed here — a redeemed elevation starts a coding agent with full
# permissions, which is not a thing a test may do.
EPROJ="$(mktemp -d /tmp/ignis-validate-eldisp-XXXXXX)"
OUT="$(python3 "$CTL" op job.dispatch --json \
       "{\"project_dir\":\"${EPROJ}\",\"instruction\":\"validation: never confirmed\",\"elevated\":true}" 2>/dev/null)"
EJ="$(jq -r '.confirm.summary.job_id // ""' <<<"$OUT")"
if [ "$(jq -r .error.code <<<"$OUT")" = "needs_confirm" ] \
    && [ "$(jq -r '.confirm.ttl' <<<"$OUT")" = "120" ] && [ -n "$EJ" ] \
    && [ "$(jq -r .status "${JOBS_DIR}/job-${EJ}.json")" = "pending" ] \
    && [ "$(jq -r .perm "${JOBS_DIR}/job-${EJ}.json")" = "edits" ] \
    && [ ! -e "${JOBS_DIR}/job-${EJ}.log" ]; then
    ok "op-dispatch-elevated-arms"
else bad "op-dispatch-elevated-arms" "$OUT"; fi
# An unelevated dispatch that names no project ASKS rather than guessing, and
# it is a DISTINCT code from a malformed argument — that distinction is what
# bind() turns into the clarifying question (§5.2).
OUT="$(python3 "$CTL" op job.dispatch --arg instruction="add a webinar page" 2>/dev/null)"
OUT2="$(python3 "$CTL" op job.dispatch --json '{"instruction":""}' 2>/dev/null)"
if [ "$(jq -r .error.code <<<"$OUT")" = "project_required" ] \
    && [ "$(jq -r .error.code <<<"$OUT2")" = "bad_args" ]; then
    ok "op-dispatch-project-required"
else bad "op-dispatch-project-required" "$OUT / $OUT2"; fi
rm -rf "$EPROJ" "$CONF_DIR" "${JOBS_DIR}"/job-*.json "${JOBS_DIR}"/job-*.log \
       "${IGNIS_AGENTS_DIR}/focus.json"

# `plan` ROUTES AND BINDS, and executes nothing. Phase 2 shipped the routing
# half marked `partial: true` because bind() did not exist; Phase 4 built it
# and dropped the marker, so this asserts the thing the marker was standing in
# for: an utterance turns into an EXACT invocation. "task three" becomes
# job_id 9993 because a record with that id is on disk — never because a model
# produced the number.
#
# Still pure, and that is half the point: no focus moves, no record is
# written, nothing is armed and nothing is spawned. `plan` is the test surface
# Phase 4 was after — an utterance's bound invocation, asserted without
# dispatching a real agent.
NOW=$(date +%s)
printf '{"id":9993,"agent":"claude","project":"planning","dir":"/tmp","prompt":"x","status":"done","name":"Planchar","started":%s,"updated":%s}' "$NOW" "$NOW" > "${JOBS_DIR}/job-9993.json"
OUT="$(python3 "$CTL" plan "stop task 9993" 2>/dev/null)"
if [ "$(jq -r .stage <<<"$OUT")" = "op" ] \
    && [ "$(jq -r '.partial // "absent"' <<<"$OUT")" = "absent" ] \
    && [ "$(jq -r .intent.intent <<<"$OUT")" = "stop" ] \
    && [ "$(jq -r .op <<<"$OUT")" = "job.stop" ] \
    && [ "$(jq -r .args.job_id <<<"$OUT")" = "9993" ] \
    && [ "$(jq -r '.candidate_ops | index("job.stop") != null' <<<"$OUT")" = "true" ] \
    && [ ! -e "${IGNIS_AGENTS_DIR}/focus.json" ] \
    && [ "$(jq -r .status "${JOBS_DIR}/job-9993.json")" = "done" ]; then
    ok "plan-binds-no-side-effects"
else bad "plan-binds-no-side-effects" "$OUT"; fi
# A refusal bind() reaches on its own is reported as one, with a code rather
# than a sentence — the same rule an op's Err follows, so that rewording the
# spoken line can never change what bind decided.
rm -f "${JOBS_DIR}"/job-*.json
OUT="$(python3 "$CTL" plan "stop the clock task" 2>/dev/null)"
if [ "$(jq -r .stage <<<"$OUT")" = "refuse" ] \
    && [ "$(jq -r .op <<<"$OUT")" = "job.stop" ] \
    && [ "$(jq -r .refusal <<<"$OUT")" = "no_job" ] \
    && [ "$(jq -r '.args // "null"' <<<"$OUT")" = "null" ]; then
    ok "plan-refusal-is-a-code"
else bad "plan-refusal-is-a-code" "$OUT"; fi

# THE LOOP OF 2026-08-15 09:26, ASSERTED. A half-said command used to split in
# two: a missing PROJECT asked and remembered, a missing INSTRUCTION refused
# and remembered nothing — so the next utterance was routed from scratch, the
# project the user had already named went with it, and asking twice earned the
# same sentence twice. Every hole is a question now, and every question
# carries what was already known into the clarify-pending merge.
#
# Bind-level rather than through `plan`, deliberately: these are decisions,
# not repairs, and pinning them must not depend on what a model does with a
# sentence today. `load_projects` is stubbed for the same reason — the user's
# own project list is not a fixture.
rm -f "${IGNIS_AGENTS_DIR}/clarify-pending.json"
R="$(python3 - "$CTL" 2>&1 <<'PYEOF'
import importlib.util, json, os, sys, time
sys.path.insert(0, os.path.dirname(os.path.abspath(sys.argv[1])))
spec = importlib.util.spec_from_file_location("ctl", sys.argv[1])
ctl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ctl)
import ignis_ops as ops
ctl.load_projects = lambda *a, **k: {"blog": "/tmp/ignis-validate-blog"}

p = ctl.bind({"op": "job.dispatch", "instruction": "", "project": "blog"},
             caller="voice")
assert p["kind"] == "ask", p
assert "blog" in p["question"], p
assert p["remember"] and "blog" in p["remember"], p

p = ctl.bind({"op": "job.dispatch", "instruction": "", "elevated": True},
             caller="voice")
assert p["kind"] == "ask" and "full permissions" in p["remember"], p

# The same hole with words in it: an instruction that only ASKS FOR a task
# describes no work, and starting an agent whose entire brief is "spin up a
# new task" is worse than asking. All words filler, never any — one real word
# makes it a task.
for said in ("spin up a new task", "create a new one", "make a new job"):
    p = ctl.bind({"op": "job.dispatch", "instruction": said,
                  "project": "blog"}, caller="voice")
    assert p["kind"] == "ask", (said, p)
for said in ("add a new task runner", "start the server", "run the tests"):
    p = ctl.bind({"op": "job.dispatch", "instruction": said,
                  "project": "blog"}, caller="voice")
    assert p["kind"] == "op" and p["args"]["instruction"] == said, (said, p)

p = ctl.bind({"op": "job.send", "instruction": "", "target": "task two"},
             caller="voice")
assert p["kind"] == "ask" and p["remember"] == "tell task two", p

p = ctl.bind({"op": "reminder.create", "when": "whenever", "text": "stretch"},
             caller="voice")
assert p["kind"] == "ask" and "stretch" in p["remember"], p

# Still pure: a question is ARMED by perform(), never by bind().
assert not os.path.exists(os.path.join(ctl.AGENTS_DIR,
                                       "clarify-pending.json")), "bind armed"

# And a named project narrows the status report — to a DIRECTORY, resolved
# here, because a name is speech and a directory is an identity.
p = ctl.bind({"op": "status.facts", "project": "blog"}, caller="voice")
assert p["args"] == {"project_dir": "/tmp/ignis-validate-blog"}, p
p = ctl.bind({"op": "status.facts", "project": "florb"}, caller="voice")
assert p["kind"] == "refuse" and p["code"] == "unknown_project", p
assert ctl.bind({"op": "status.facts"}, caller="voice")["args"] == {}, "board"

# The op really filters, and the router is really told it may ask for one.
now = int(time.time())
for jid, d in ((8801, "/tmp/ignis-validate-blog"), (8802, "/tmp/somewhere")):
    with open(os.path.join(ops.JOBS_DIR, "job-%d.json" % jid), "w") as fh:
        json.dump({"id": jid, "agent": "claude", "project": os.path.basename(d),
                   "dir": d, "prompt": "x", "status": "running",
                   "started": now, "updated": now}, fh)
try:
    board = ops.execute("status.facts", {}, ctl._ctx("cli"))["data"]["facts"]
    scoped = ops.execute("status.facts",
                         {"project_dir": "/tmp/ignis-validate-blog"},
                         ctl._ctx("cli"))["data"]["facts"]
finally:
    for jid in (8801, 8802):
        os.remove(os.path.join(ops.JOBS_DIR, "job-%d.json" % jid))
assert [f for f in board if "8801" in f] and [f for f in board if "8802" in f]
assert [f for f in scoped if "8801" in f], scoped
assert not [f for f in scoped if "8802" in f], scoped
line = [l for l in ctl.ROUTER_PROMPT.splitlines()
        if l.startswith('- "status.facts"')]
assert line and "project" in line[0], line
print("OK")
PYEOF
)"
if [ "$R" = "OK" ]; then ok "bind-asks-and-remembers"
else bad "bind-asks-and-remembers" "$R"; fi

# THE ONE THE ROUTER CANNOT BE TRUSTED WITH. The schema a model answers is
# GENERATED from catalog("voice"), and no exact identity may appear in it: a
# model asked for a `job_id` invents one, which is why do_status carries a
# digit guard at all. `ignis_ops.op()` enforces the rule at import — a spoken
# slot may not share a name with an argument of an EXACT type — and this
# asserts the consequence end to end, on the actual schema route() sends.
R="$(python3 - "$CTL" 2>&1 <<'PYEOF'
import importlib.util, sys
spec = importlib.util.spec_from_file_location("ctl", sys.argv[1])
ctl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ctl)
import ignis_ops as ops

props = set(ctl.ROUTER_SCHEMA["properties"])
exact = {k for spec_ in ops.REGISTRY.values() for k, a in spec_.args.items()
         if a.get("type", "string") in ops.EXACT_TYPES}
assert exact, "no exact-typed arguments at all — the check proves nothing"
leaked = props & exact
assert not leaked, "the router can name an exact argument: %s" % sorted(leaked)
assert props - {"op"} <= set(ops.SPOKEN_SLOTS), \
    "schema property outside SPOKEN_SLOTS: %s" % sorted(props - {"op"})

# Every op in the enum is one the voice caller may invoke, and confirm.redeem
# is not among them — the model is never told that op exists (§3.4).
enum = set(ctl.ROUTER_SCHEMA["properties"]["op"]["enum"])
assert "confirm.redeem" not in enum, "the router can name confirm.redeem"
assert enum - set(ctl.NON_OPS) == set(ops.catalog("voice")), \
    "enum is not the voice catalogue: %s" % sorted(
        enum - set(ctl.NON_OPS) ^ set(ops.catalog("voice")))
# ...and the prompt names exactly the same set, because it is generated from
# it. A prompt that advertised an op the schema forbids is drift #22 again.
for name in enum:
    assert '"%s"' % name in ctl.ROUTER_PROMPT, "prompt omits %r" % name
# Adding a speakable op must not require touching a prompt OR an if-chain:
# every one has a resolver and a phraser, or it is unreachable/unsayable.
assert set(ctl._BINDERS) == set(ops.catalog("voice")), \
    "binders vs catalogue: %s" % sorted(
        set(ctl._BINDERS) ^ set(ops.catalog("voice")))
assert set(ctl._PHRASE) == set(ctl._BINDERS), \
    "phrasers vs binders: %s" % sorted(set(ctl._PHRASE) ^ set(ctl._BINDERS))
# The label route() reports beside the op has to be derivable for all of them.
assert set(ops.catalog("voice")) <= set(ctl.OP_INTENT), "OP_INTENT is partial"
print("ok")
PYEOF
)"
if [ "$R" = "ok" ]; then ok "router-schema-generated"; else bad "router-schema-generated" "$R"; fi

# The intent -> candidate-op map is the only place that correspondence is
# data rather than a chain of elifs, so it is the only place it can rot. An
# intent route() can emit with no entry would make `plan` silently claim no
# op exists; an op name that has been renamed would make it name a ghost.
R="$(python3 - "$CTL" 2>&1 <<'PYEOF'
import importlib.util, sys
spec = importlib.util.spec_from_file_location("ctl", sys.argv[1])
ctl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ctl)
import ignis_ops
assert set(ctl.INTENT_OPS) == ctl.INTENTS, \
    "map vs INTENTS: %s" % sorted(set(ctl.INTENT_OPS) ^ ctl.INTENTS)
for intent, names in ctl.INTENT_OPS.items():
    for n in names:
        assert n in ignis_ops.REGISTRY, "%s names a ghost op %r" % (intent, n)
# chat and confirm reach no op BY DESIGN — chat is the absence of a verb, and
# nothing spoken may ever reach confirm.redeem (§0.2, §3.4). If either ever
# grows an entry, that is the thing to notice.
assert ctl.INTENT_OPS["chat"] == [] and ctl.INTENT_OPS["confirm"] == []
print("ok")
PYEOF
)"
if [ "$R" = "ok" ]; then ok "plan-intent-map"; else bad "plan-intent-map" "$R"; fi

# EVERY VERB THAT STILL HAS A CALLER WORKS. agentspeak, ignis-job.sh, hush.sh,
# the Claude hooks, the `ignis` wrapper, ignis-web.py, this suite and
# ignis-ctl.py itself (`ack` is re-entrant)
# shell out to these by name, so a rename is a broken machine rather than a
# failed refactor. And the help that names them is GENERATED from the same
# table main() dispatches on, which is drift #1-#10 closed by construction: the
# docstring cannot omit a verb that exists, or advertise one that does not.
#
# THREE VERBS ARE ASSERTED GONE, which is the other half of the same promise.
# §4.1 offered the legacy verbs one release; Phase 5 is that release, and it
# spent it on exactly the three with no caller anywhere on this machine —
# `stop-job-id` and `focus-job` (the board reached them by spawning this file
# and now executes the ops in its own process) and `reminders`. A verb the
# suite alone calls stayed, because the suite calling it is what makes it the
# only end-to-end test of the spoken path that needs no microphone.
R="$(python3 - "$CTL" 2>&1 <<'PYEOF'
import importlib.util, sys
spec = importlib.util.spec_from_file_location("ctl", sys.argv[1])
ctl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ctl)
import ignis_ops

KEPT = {"handle", "route", "dispatch", "stop-job", "send", "read", "diff",
        "undo", "parse-when", "jobs", "status", "status-facts", "clarify",
        "clarify-prompt", "resolve", "ack"}
gone = sorted(KEPT - set(ctl.VERBS))
assert not gone, "verbs dropped: %s" % gone
for new in ("op", "ops", "plan"):
    assert new in ctl.VERBS, "%s is not registered" % new
# Retired in Phase 5, and asserted gone rather than merely unlisted: a verb
# quietly re-added is a second route into an op, with its own arguments and
# its own guesses, which is the shape this layer exists to delete.
# `murmur` went 2026-11-26 with the mid-wait filler it ran (user request).
RETIRED = {"stop-job-id", "focus-job", "reminders", "murmur"}
back = sorted(RETIRED & set(ctl.VERBS))
assert not back, "retired verbs are back: %s" % back
for wrapper in ("do_stop_id", "do_focus_id", "murmur_watch"):
    assert not hasattr(ctl, wrapper), "%s survived its verb" % wrapper

text = ctl.usage()
for name in ctl.VERBS:
    assert "\n  %s " % name in text, "help omits the verb %r" % name
for name in ignis_ops.REGISTRY:
    assert "\n  %s " % name in text, "help omits the op %r" % name
for intent in ctl.INTENTS:
    assert intent in text.rsplit("Intents", 1)[-1], intent
# The docstring must not carry a hand-written verb list again. This exact
# line is what drift #1 was: a verb advertised as taking an id, which in fact
# takes a fuzzy target and stops whichever task scores highest.
doc = ctl.__doc__ or ""
assert "ignis-ctl.py stop-job <id>" not in doc, "the drifting list is back"
print("ok")
PYEOF
)"
if [ "$R" = "ok" ]; then ok "cli-verbs-and-help"; else bad "cli-verbs-and-help" "$R"; fi

# THE DOCS ARE PART OF THE INTERFACE, so they get an assertion rather than a
# review. A hand-kept verb table once omitted eight of twenty-two verbs
# unnoticed. The tables are rendered
# from `VERBS` and `ignis_ops.REGISTRY` now, and this is what makes "rendered"
# mean something — add a verb or an op without writing it down and the suite
# fails. It asserts presence, not wording: the help text may be reworded
# without a doc edit, but a NAME cannot appear in one place and not the other.
R="$(python3 - "$CTL" "$REPO_DIR" 2>&1 <<'PYEOF'
import importlib.util, sys
spec = importlib.util.spec_from_file_location("ctl", sys.argv[1])
ctl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ctl)
import ignis_ops

repo = sys.argv[2]
ref = open(repo + "/docs/reference.md").read()
proto = open(repo + "/docs/command-protocol.md").read()

for verb in ctl.VERBS:
    assert "| `%s" % verb in ref, "reference.md omits the verb %r" % verb
for name in ignis_ops.REGISTRY:
    assert "| `%s` |" % name in ref, "reference.md omits the op %r" % name
    assert "`%s`" % name in proto, "command-protocol omits the op %r" % name
# ...and the other direction, for the three verbs Phase 5 retired: a table row
# for a verb that no longer exists is the same failure with the sign flipped.
for gone in ("stop-job-id", "focus-job", "reminders"):
    assert "| `%s" % gone not in ref, \
        "reference.md still lists the retired verb %r" % gone
print("ok")
PYEOF
)"
if [ "$R" = "ok" ]; then ok "docs-name-every-verb-and-op"; else bad "docs-name-every-verb-and-op" "$R"; fi

# A pronoun means the focused task (AGENTS.md). The clarifier's model may
# resolve it elsewhere; _pin_pronoun_to_focus puts the focus back unless the
# user named a task themselves ("too"/"to"/"for" are not task numbers).
R="$(python3 - "$CTL" <<'PYEOF'
import importlib.util, sys
spec = importlib.util.spec_from_file_location("ctl", sys.argv[1])
ctl = importlib.util.module_from_spec(spec); spec.loader.exec_module(ctl)
ctl.get_focus = lambda *a, **k: 4
ctl.load_jobs = lambda: [{"id": 3, "name": "Rydia"}, {"id": 4, "name": "Locke"}]
ctl.log = lambda *a: None
cases = [("Tell him to run the linter too.", "Tell task 3 to run the linter too.", "Tell task 4 to run the linter too."),
         ("tell task three to stop it", "tell task 3 to stop", "tell task 3 to stop"),
         ("what did Rydia say about it", "what did task 3 say", "what did task 3 say"),
         ("how is it going", "status report", "status report")]
bad = [(s, ctl._pin_pronoun_to_focus(s, c)) for s, c, want in cases
       if ctl._pin_pronoun_to_focus(s, c) != want]
print("ok" if not bad else bad)
PYEOF
)"
[ "$R" = "ok" ] && ok "clarify-pronoun-pins-focus" || bad "clarify-pronoun-pins-focus" "$R"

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

# Vocab correction must not eat ordinary English (2026-08-07): the
# 0.70/0.74 fuzzy bar rewrote "some"/"come"/"hope" -> "home" and "the
# voice pipeline" -> "the voicemode pipeline". Replaying .voice/
# stt-history.jsonl through the old code with today's hotwords showed it
# would corrupt 304 of 15,054 transcripts (2.0%); the fix brings that to
# 5 (0.03%) and adds no rewrite the old code did not already make.
# Ratio alone cannot tell a mangle from a word ("orpheu" 0.92 vs "llama"
# 0.91) — only a real word list can.
R="$("${REPO_DIR}/.venv/bin/python" - "$REPO_DIR" 2>&1 <<'PYEOF'
import importlib.util, sys
sys.path.insert(0, sys.argv[1] + "/orpheus")
spec = importlib.util.spec_from_file_location(
    "tr", sys.argv[1] + "/orpheus/transcribe.py")
tr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tr)
# "home" and "hyperspace" are exactly the incidental directory names the
# registry filter now drops — pinned here as hotwords anyway, because
# fix_vocab must be safe even when something junk-shaped gets in.
hot = ("claude, opencode, Orpheus, Whisper, ollama, voicemode, "
       "worktree, distrobox, home, hyperspace, Qwen")
fix = lambda s: tr.fix_vocab(s, hot)[0]
for s in ("the voice pipeline", "llama 3.2 is small", "open the code",
          "i hope so", "come on, people", "some more of that",
          "the black hole", "70,000 homes", "cloud storage",
          "her sacred treasure", "Stop task three immediately please."):
    assert fix(s) == s, "over-matched: %s -> %s" % (s, fix(s))
# ...but non-words still map back: spacing (exact squashed match),
# aliases, and genuine character fuzz all keep working.
assert fix("voice mode is on") == "voicemode is on"
assert fix("commit the work tree") == "commit the worktree"
assert fix("Oppencode") == "opencode"
assert fix("orpheu speaks") == "Orpheus speaks"
assert fix("claud") == "claude"
assert fix("run the wisper benchmark") == "run the Whisper benchmark"
# A missing system word list must degrade, never raise.
tr.LEXICON_PATHS, tr._lexicon_cache = ("/nonexistent/words",), None
assert fix("the voice pipeline") == "the voice pipeline"
assert fix("Oppencode") == "opencode"
print("ok")
PYEOF
)"
if [ "$R" = "ok" ]; then ok "fix-vocab-overmatch"; else bad "fix-vocab-overmatch" "$R"; fi

# Registry-derived hotwords (2026-08-07): a directory lands in the agent
# registry only because someone once ran an agent in it, so it must earn
# its hotword slot — "home" (from /var/home), "akhil" ($HOME) and
# "Desktop" all reached the live vocabulary, and "home" is what drove the
# fix_vocab corruption above. Curated sources (job codenames, the
# projects file, caller extras) are never filtered. Neither signal works
# alone: .git alone loses non-repo projects, the word list alone loses
# repos named in plain English.
R="$("${REPO_DIR}/.venv/bin/python" - "$REPO_DIR" 2>&1 <<'PYEOF'
import importlib.util, json, os, shutil, sys, tempfile, time
sys.path.insert(0, sys.argv[1] + "/orpheus")
spec = importlib.util.spec_from_file_location(
    "tr", sys.argv[1] + "/orpheus/transcribe.py")
tr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tr)

home = os.path.expanduser("~")
root = tempfile.mkdtemp(prefix="ignis-hotwords-")
try:
    for d in ("registry", "jobs", "p/live-animation/.git", "p/amd-minimax",
              "p/hyperspace", "p/ignis-memory"):
        os.makedirs(root + "/" + d)
    with open(root + "/p/ignis-memory/.git", "w") as f:
        f.write("gitdir: /elsewhere\n")   # a worktree's .git is a FILE
    for i, d in enumerate([home, os.path.dirname(home), home + "/Desktop",
                           "/var/mnt", "/tmp", root + "/p/live-animation",
                           root + "/p/amd-minimax", root + "/p/hyperspace",
                           root + "/p/ignis-memory"]):
        with open("%s/registry/%d.json" % (root, i), "w") as f:
            json.dump({"dir": d}, f)
    tr.AGENTS_DIR, tr.PROJECTS_FILE = root, root + "/none"
    hot = lambda e="": [w.strip().lower() for w in tr.build_hotwords(e).split(",")]

    # Filesystem furniture and plain English never become hotwords.
    got = hot()
    for junk in (os.path.basename(home), os.path.basename(os.path.dirname(home)),
                 "desktop", "mnt", "tmp", "hyperspace"):
        assert junk not in got, junk
    # A git repo keeps its slot even when the name is ordinary English,
    # whether .git is a directory or a worktree's file.
    assert "live-animation" in got and "ignis-memory" in got, got
    # A real project that is NOT a repo survives on its name alone —
    # that needs a word list, so it is skipped rather than guessed at.
    assert ("amd-minimax" in got) == tr.lexicon()[1], got
    for w in tr.STATIC_HOTWORDS:
        assert w.lower() in got, w
    assert "some-extra" in hot("some-extra")

    # Curated sources bypass the filter: naming a project gets you it,
    # ordinary word or not — still deduped case-insensitively.
    with open(root + "/jobs/j.json", "w") as f:
        json.dump({"name": "Hyperspace", "project": "home",
                   "updated": time.time()}, f)
    with open(root + "/projects", "w") as f:
        f.write("Documents\t/x\n")
    tr.PROJECTS_FILE = root + "/projects"
    got = hot("hyperspace")
    for w in ("hyperspace", "home", "documents"):
        assert w in got, w
    assert got.count("hyperspace") == 1, got

    # A missing registry is not an error, just fewer hotwords, and the
    # list still respects faster-whisper's cap.
    tr.AGENTS_DIR = root + "/gone"
    assert hot()[:2] == ["claude", "opencode"] and len(hot()) <= 40
finally:
    shutil.rmtree(root, ignore_errors=True)
print("ok")
PYEOF
)"
if [ "$R" = "ok" ]; then ok "hotword-registry-filter"; else bad "hotword-registry-filter" "$R"; fi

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
    # A line in agentspeak.log is NOT evidence that anything was said: it is
    # written before _speak_raw picks a sink, so with scripts/ignis-web.py
    # running and no browser tab open the utterance is deliberately dropped
    # ("dropped (no browser session)" in speak-debug.log) and asserting on
    # the log alone verifies nothing. Assert the sink instead, on whichever
    # of the two paths is live:
    #   browser  — the server accepted it AND went `speaking` (real audio).
    #   speakers — speak.py reported the audio it synthesised and played.
    SPEAK_DBG="${REPO_DIR}/.voice/speak-debug.log"
    WEB_BASE="${IGNIS_WEB_BASE:-http://127.0.0.1:8787}"
    SESSIONS="$(curl -sf -m2 "${WEB_BASE}/healthz" 2>/dev/null | jq -r '.sessions // empty' 2>/dev/null)"
    SPEAK_ENV=(env -u IGNIS_NO_SPEAK)
    SINK="local speakers"
    WATCH=""
    if [ -n "${SESSIONS:-}" ] && [ "$SESSIONS" -gt 0 ] 2>/dev/null; then
        # A page is open: the browser is the sink, and `speaking` going true
        # is the proof audio was really synthesised for it. Watch from
        # before the utterance — /speak returns long before the first sample.
        SINK="browser (${SESSIONS} session(s) open)"
        WATCH="${IGNIS_AGENTS_DIR}/speaking-seen"
        # Only an edge we cause counts: let anything already in flight
        # finish, or a previous utterance answers for ours.
        for _ in $(seq 1 60); do
            [ "$(curl -sf -m1 "${WEB_BASE}/healthz" 2>/dev/null \
                 | jq -r '.speaking // false' 2>/dev/null)" = "false" ] && break
            sleep 0.5
        done
        ( for _ in $(seq 1 600); do
              [ "$(curl -sf -m1 "${WEB_BASE}/healthz" 2>/dev/null \
                   | jq -r '.speaking // false' 2>/dev/null)" = "true" ] \
                  && { : > "$WATCH"; break; }
              sleep 0.2
          done ) & WATCH_PID=$!
    elif [ -n "${SESSIONS:-}" ]; then
        # The server is up but no tab is open, so the web sink would gate
        # this on purpose. Force the local path — otherwise the only thing
        # under test is a deliberate drop.
        SINK="local speakers (server up, no tab — web sink bypassed)"
        SPEAK_ENV+=(IGNIS_WEB_SINK=0)
    fi
    BEFORE="$(wc -l < "$SPEAK_LOG" 2>/dev/null || echo 0)"
    DBG_AT="$(wc -c < "$SPEAK_DBG" 2>/dev/null || echo 0)"
    OUT="$("${SPEAK_ENV[@]}" "${REPO_DIR}/ignis" --once "status report" 2>/dev/null)"
    AFTER="$(wc -l < "$SPEAK_LOG" 2>/dev/null || echo 0)"
    SPOKE=0
    if [ -n "$WATCH" ]; then
        for _ in $(seq 1 300); do
            [ -f "$WATCH" ] && break
            sleep 0.5
        done
        [ -f "$WATCH" ] && SPOKE=1
        kill "$WATCH_PID" 2>/dev/null; wait "$WATCH_PID" 2>/dev/null
        rm -f "$WATCH"
    else
        # speak.py's own report of what it synthesised and played, via
        # _speak_raw's stdout: "(3.0s audio, 1.0s first-chunk latency, ...)".
        NEW_DBG="$(tail -c "+$((DBG_AT + 1))" "$SPEAK_DBG" 2>/dev/null)"
        grep -qE '[0-9]+\.[0-9]+s audio, [0-9]+\.[0-9]+s first-chunk latency' \
            <<<"$NEW_DBG" && SPOKE=1
        grep -q "dropped (no browser session)" <<<"$NEW_DBG" && SPOKE=0
    fi
    if [ -n "${OUT// /}" ] && [ "$AFTER" -gt "$BEFORE" ] && [ "$SPOKE" -eq 1 ]; then
        ok "ignis-speaks"
    else
        bad "ignis-speaks" "out='$(head -c 60 <<<"$OUT")' log ${BEFORE}->${AFTER} \
sink=${SINK} spoke=${SPOKE}"
    fi
fi

say "Pronunciation dictionary (orpheus/lexicon.toml)"
# Voice- and context-specific entries, add's ordering, live reload, and a
# broken edit keeping the last good copy. Runs on a scratch copy.
LEX_TMP="$(mktemp -d /dev/shm/ignis-lex.XXXXXX)"
cp "${REPO_DIR}/orpheus/lexicon.toml" "${LEX_TMP}/l.toml"
LEX_OUT="$(IGNIS_LEXICON="${LEX_TMP}/l.toml" python3 - "$REPO_DIR" 2>/dev/null <<'PYEOF'
import os, subprocess, sys, time
repo = sys.argv[1]; sys.path.insert(0, repo + "/orpheus")
import pronounce as p
path = os.environ["IGNIS_LEXICON"]
def lex(*a):
    subprocess.run([sys.executable, repo + "/scripts/ignis-lexicon.py", *a],
                   check=True, capture_output=True)
t = "Claude on tts-amd, the SNAC daemon, Aranea and Rinoa."
print("voice-orpheus", p.normalize(t, "orpheus") == "Claude on TTS AMD, the SNAC daemon, Aranea and Rinoah.")
print("voice-pocket", p.normalize(t, "pocket") == "Claude on TTS A M D, the snack daemon, Arranea and Rinoah.")
lex("add", "live", "lyve", "--after", r"\s*(?:voice|stream)\b", "--why", "t")
print("context", p.normalize("the live voice where they live", "pocket") == "the lyve voice where they live")
lex("add", "qwen", "Kwenn", "--voice", "pocket", "--why", "t")
print("add-order", p.normalize("Qwen", "pocket") == "Kwenn" and p.normalize("Qwen", "orpheus") == "Kwen")
time.sleep(0.02)
open(path, "a").write("\n[[entry]]\nword = 'oops'\n")
print("bad-file-kept", p.normalize("Qwen", "pocket") == "Kwenn")
PYEOF
)"
rm -rf "${LEX_TMP:?}"
for k in voice-orpheus voice-pocket context add-order bad-file-kept; do
    if grep -qx "$k True" <<<"$LEX_OUT"; then ok "lexicon-$k"
    else bad "lexicon-$k" "$(grep "^$k " <<<"$LEX_OUT" || echo 'did not run')"; fi
done

say "System echo cancellation (scripts/ignis-aec.py plan)"
# The pure planner on fixture audio graphs: nothing touches PipeWire.
AEC_OUT="$(python3 - "$REPO_DIR" 2>&1 <<'PYEOF'
import importlib.util, sys
spec = importlib.util.spec_from_file_location("aec", sys.argv[1] + "/scripts/ignis-aec.py")
a = importlib.util.module_from_spec(spec); spec.loader.exec_module(a)
BT, HDMI, MIC = "bluez_output.x", "alsa_output.hdmi", "alsa_input.blue"
def snap(dsink, dsrc, mod=None, play=BT, cap=MIC, inputs=(), outputs=()):
    sinks = [{"index": 1, "name": BT, "owner_module": 4294967295, "properties": {"priority.session": "1010"}},
             {"index": 2, "name": HDMI, "owner_module": 4294967295, "properties": {"priority.session": "900"}}]
    sources = [{"index": 1, "name": BT + ".monitor", "owner_module": 4294967295, "properties": {"device.class": "monitor"}},
               {"index": 3, "name": MIC, "owner_module": 4294967295, "properties": {"priority.session": "2000"}}]
    sin, sout, mods = list(inputs), list(outputs), []
    if mod is not None:
        mods = [{"index": mod, "name": "module-echo-cancel", "argument": "sink_name=" + a.SINK}]
        sinks.append({"index": 9, "name": a.SINK, "owner_module": mod, "properties": {}})
        sources.append({"index": 8, "name": a.SOURCE, "owner_module": mod, "properties": {}})
        idx = {n["name"]: n["index"] for n in sinks + sources if not n["name"].endswith(".monitor")}
        if play: sin.append({"index": 50, "sink": idx[play], "owner_module": str(mod), "properties": {"target.object": play}})
        if cap: sout.append({"index": 51, "source": idx[cap], "owner_module": str(mod), "properties": {"target.object": cap}})
    return {"info": {"default_sink_name": dsink, "default_source_name": dsrc},
            "sinks": sinks, "sources": sources, "modules": mods,
            "sink_inputs": sin, "source_outputs": sout}
P = lambda s, st={}, **k: a.plan(s, st, **k)[0]
acts = P(snap(BT, MIC))
print("load-on-defaults", len(acts) == 1 and acts[0][0] == "load-module"
      and "sink_master=" + BT in acts[0] and "source_master=" + MIC in acts[0])
print("placed-is-quiet", P(snap(a.SINK, a.SOURCE, mod=7)) == [])
print("new-output-reloads", P(snap(HDMI, a.SOURCE, mod=7)) == [["unload-module", "7"]])
print("defaults-reclaimed", P(snap(BT, MIC, mod=7)) ==
      [["set-default-sink", a.SINK], ["set-default-source", a.SOURCE]])
follow = {"index": 60, "sink": 1, "properties": {}}
pinned = {"index": 61, "sink": 1, "properties": {"target.object": BT}}
print("followers-moved-pinned-kept", P(snap(a.SINK, a.SOURCE, mod=7, inputs=[follow, pinned])) ==
      [["move-sink-input", "60", a.SINK]])
acts = P(snap(BT, BT + ".monitor"), {"source": MIC})
print("monitor-never-the-mic", bool(acts) and "source_master=" + MIC in acts[0])
print("settling-waits", P(snap(a.SINK, a.SOURCE, mod=7, play=None, cap=None), settling=True) == []
      and P(snap(a.SINK, a.SOURCE, mod=7, play=None, cap=None)) == [["unload-module", "7"]])
s = snap(BT, MIC); s["sinks"] = []
print("no-speakers-waits", P(s) == [])
PYEOF
)"
for k in load-on-defaults placed-is-quiet new-output-reloads defaults-reclaimed \
         followers-moved-pinned-kept monitor-never-the-mic settling-waits no-speakers-waits; do
    if grep -qx "$k True" <<<"$AEC_OUT"; then ok "aec-$k"
    else bad "aec-$k" "$(grep "^$k " <<<"$AEC_OUT" || tail -3 <<<"$AEC_OUT")"; fi
done

say "Voiceprint gate (scripts/ignis_voiceprint.py)"
# Policy, enrolment and scoring with a fake embedder: a sample's "voice" is
# its first value, so no model loads. Scratch profile dir.
VP_TMP="$(mktemp -d /dev/shm/ignis-vp.XXXXXX)"
VP_OUT="$(IGNIS_VOICEPRINT=auto "${REPO_DIR}/.venv/bin/python" - "$REPO_DIR" "$VP_TMP" 2>&1 <<'PYEOF'
import sys, numpy as np
sys.path.insert(0, sys.argv[1] + "/scripts")
import ignis_voiceprint as v
rng = np.random.default_rng(0)
base = {k: rng.standard_normal(192) for k in ("user", "tv", "other")}
VOICES = ["user", "tv", "other"]
def fake(x):                      # the voice is the signal level (median); jitter per call
    k = VOICES[min(2, max(0, int(round(float(np.median(np.abs(x))) * 10)) - 1))]
    return base[k] + 0.3 * rng.standard_normal(192)
def utt(k, s=2.5, lead=0.0):          # user 0.1, tv 0.2, other 0.3; silent tail `lead`
    x = np.full(int(s * v.SR), (VOICES.index(k) + 1) / 10, np.float32)
    return np.concatenate([x, np.zeros(int(lead * v.SR), np.float32)])
vp = v.Voiceprint(vp_dir=sys.argv[2], embedder=fake)
r = vp.check(utt("tv"), 2.0)
print("unenrolled-passes", r["verdict"] == "unenrolled" and not r["drop"] and not vp.enforcing())
for _ in range(4):
    vp.enroll(vp.embed(utt("user", 4)), 4.0)
print("shadow-until-enough", not vp.enforcing() and not vp.check(utt("tv"), 2.0)["drop"])
for _ in range(3):
    vp.enroll(vp.embed(utt("user", 4)), 4.0)
print("enforces-once-enrolled", vp.enforcing())
print("user-passes", vp.check(utt("user"), 2.0)["verdict"] == "you")
print("tv-dropped", vp.check(utt("tv"), 2.5)["drop"] and vp.check(utt("other"), 2.5)["drop"])
print("under-1s-never-judged", not vp.check(utt("tv", 0.6), 0.6)["drop"])
print("short-tier-drops-clear-mismatch", vp.check(utt("tv", 1.5), 1.5)["drop"])
mixed = np.concatenate([utt("tv", 3.0), utt("user", 1.6), utt("tv", 4.0)])
r = vp.check(mixed, len(mixed) / v.SR)
print("windows-keep-user-inside-tv", not r["drop"] and r["crop"] is not None
      and r["crop"][0] <= 3.0 * v.SR <= r["crop"][1] and r["crop"][1] - r["crop"][0] < 4.0 * v.SR)
tvlong = np.concatenate([utt("tv", 4.0), utt("other", 4.0)])
print("windows-still-drop-tv", vp.check(tvlong, 8.0)["drop"])
print("trim-drops-silent-tail", abs(len(v.trim(utt("user", 1.0, lead=1.4))) / v.SR - 1.0) < 0.15
      and vp.check(utt("tv", 1.5, lead=1.4), 2.9)["speech"] < 1.7)
print("shadow-never-drops", not v.decide(0.0, 99, 99, mode="shadow")[1])
print("off-loads-nothing", not v.decide(0.0, 99, 99, mode="off")[1])
for _ in range(v.MAX_EMB + 5):
    vp.enroll(vp.embed(utt("user", 1)), 1.0)
print("profile-capped", vp.enrolled()[0] == v.MAX_EMB)
vp2 = v.Voiceprint(vp_dir=sys.argv[2], embedder=fake)   # what a second process sees
print("profile-shared", vp2.enrolled() == vp.enrolled())
PYEOF
)"
rm -rf "${VP_TMP:?}"
for k in unenrolled-passes shadow-until-enough enforces-once-enrolled user-passes tv-dropped \
         under-1s-never-judged short-tier-drops-clear-mismatch windows-keep-user-inside-tv windows-still-drop-tv \
         trim-drops-silent-tail shadow-never-drops off-loads-nothing profile-capped profile-shared; do
    if grep -qx "$k True" <<<"$VP_OUT"; then ok "voiceprint-$k"
    else bad "voiceprint-$k" "$(grep "^$k " <<<"$VP_OUT" || tail -3 <<<"$VP_OUT")"; fi
done

say "Brain and learned authority (scripts/ignis-brain.py, ignis-mcp.py, ignis_authority.py)"
# A fake `claude` stands in for the brain: it records its argv and answers
# with canned JSON, so nothing leaves the machine. Jobs never spawn
# (spawn_job is stubbed in the Python half).
BR_TMP="$(mktemp -d "${IGNIS_AGENTS_DIR}/brain-test.XXXXXX")"
mkdir -p "${BR_TMP}/proj" && git -C "${BR_TMP}/proj" init -q
cat > "${BR_TMP}/fake-claude" <<'SHEOF'
#!/usr/bin/env bash
printf '%s\n' "$@" > "${BR_TMP}/argv.$(date +%s%N)"
reply="${FAKE_REPLY:-Task started, sir.}"
jq -nc --arg r "$reply" '{result: $r, session_id: "brain-s1", is_error: false}'
SHEOF
chmod +x "${BR_TMP}/fake-claude"
BR_OUT="$(BR_TMP="$BR_TMP" IGNIS_BRAIN_CMD="${BR_TMP}/fake-claude" IGNIS_BRAIN_CWD="${BR_TMP}/cwd" \
          python3 - "$REPO_DIR" "$BR_TMP" 2>&1 <<'PYEOF'
import glob, json, os, subprocess, sys
sys.path.insert(0, sys.argv[1] + "/scripts")
import ignis_ops as o, ignis_authority as A
T = sys.argv[2]
o.spawn_job = lambda job, continue_text=None: o.save_job(job)
brain, ui = o.Ctx(caller="brain", reason="asked"), o.Ctx(caller="ui")
args = {"agent": "claude", "project_dir": T + "/proj", "instruction": "x"}
def disp(i, ctx=brain, **kw):
    return o.execute("job.dispatch", dict(args, instruction="t%d" % i, **kw), ctx)
e = disp(0)
print("brain-mutation-asks", not e["ok"] and e["error"]["code"] == "needs_approval"
      and o.read_confirm(e["confirm"]["id"])["armed_by"] == "brain")
cid = e["confirm"]["id"]
r = o.execute("job.dispatch", dict(args, instruction="t0"), brain, confirm=cid)
print("brain-cannot-redeem", not r["ok"] and o.read_confirm(cid) is not None)
r = o.execute("job.dispatch", dict(args, instruction="t0"), ui, confirm=cid)
j = o.load_job_exact(r["data"]["job_id"]) if r["ok"] else {}
print("approval-runs-as-brain", r["ok"] and j.get("by") == "brain" and j.get("brain_watch") is True
      and r["authority"]["streak"] == 1 and not r["authority"]["granted"])
for i in (1, 2):
    e = disp(i); r = o.execute("job.dispatch", dict(args, instruction="t%d" % i), ui,
                               confirm=e["confirm"]["id"])
print("granted-after-streak", r["authority"]["granted_now"] and A.granted("job.dispatch@proj"))
print("granted-runs-without-card", disp(3)["ok"])
print("other-project-still-asks", not o.execute("job.dispatch", dict(
    args, project_dir=T), brain)["ok"])
print("elevation-never-learned", disp(4, elevated=True)["error"]["code"] == "needs_confirm")
e = o.execute("job.send", {"job_id": 999, "instruction": "x"}, brain)
print("doomed-request-arms-nothing", e["error"]["code"] == "no_such_job" and "confirm" not in e)
A.revoke("job.dispatch@proj")
print("revoke-takes-it-back", not A.granted("job.dispatch@proj") and not disp(5)["ok"])
e = disp(6); d = o.execute("confirm.decline", {"id": e["confirm"]["id"]}, ui)
print("decline-resets-streak", d["ok"] and d["data"]["authority"]["streak"] == 0
      and o.read_confirm(e["confirm"]["id"]) is None)
print("user-commands-ungated", o.execute("job.dispatch", dict(args, instruction="mine"),
      o.Ctx(caller="voice"))["ok"])
for _ in range(3):
    A.record("job.send@proj", True)
rounds = []
for _ in range(o.BRAIN_ROUNDS + 1):
    o.atomic_write_json(o.job_path(1), dict(o.load_job_exact(1), status="done"))
    rounds.append(o.execute("job.send", {"job_id": 1, "instruction": "more"}, brain)
                  .get("error", {}).get("code"))
print("follow-up-rounds-capped", rounds == [None] * o.BRAIN_ROUNDS + ["limit_reached"])
o.atomic_write_json(o.job_path(1), dict(o.load_job_exact(1), status="done"))
o.execute("job.send", {"job_id": 1, "instruction": "mine"}, o.Ctx(caller="voice"))
print("user-follow-up-unwatches", o.load_job_exact(1)["brain_watch"] is False)
# --- the MCP server
p = subprocess.run([sys.executable, sys.argv[1] + "/scripts/ignis-mcp.py"], text=True,
                   capture_output=True, input="\n".join(json.dumps(m) for m in [
    {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
    {"jsonrpc": "2.0", "method": "notifications/initialized"},
    {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
        "name": "job_dispatch", "arguments": dict(args, project_dir=T, reason="r")}},
    {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {
        "name": "confirm_redeem", "arguments": {"id": "x"}}}]) + "\n")
out = {m["id"]: m for m in map(json.loads, p.stdout.splitlines())}
names = {t["name"]: t for t in out[2]["result"]["tools"]}
print("mcp-tools-are-brain-ops", set(names) == {n.replace(".", "_") for n in o.catalog("brain")}
      and not {"confirm_redeem", "session_private", "voicemode_set", "authority_revoke",
               "brain_ask", "confirm_decline"} & set(names))
print("mcp-mutations-need-reason", all("reason" in t["inputSchema"].get("required", [])
      for n, t in names.items() if o.REGISTRY[n.replace("_", ".", 1)].mutates))
env = json.loads(out[3]["result"]["content"][0]["text"])
print("mcp-hides-token", env["error"]["code"] == "needs_approval" and "id" not in env["confirm"]
      and bool(env.get("hint")))
print("mcp-refuses-non-brain-op", out[4]["result"]["isError"])
# --- the runner, against the fake claude
os.environ["FAKE_REPLY"] = "Task started, sir."
o.brain_note("The user APPROVED your request: x")
r1 = subprocess.run([sys.executable, sys.argv[1] + "/scripts/ignis-brain.py", "run", "--",
                     "get it done"], text=True, capture_output=True).stdout.strip()
r2 = subprocess.run([sys.executable, sys.argv[1] + "/scripts/ignis-brain.py", "run", "--",
                     "and again"], text=True, capture_output=True).stdout.strip()
raw = [open(f).read() for f in sorted(glob.glob(T + "/argv.*"))]
argvs = [r.split("\n") for r in raw]
print("runner-replies", r1 == r2 == "Task started, sir.")
print("runner-locks-down-claude", len(argvs) == 2 and all(
    a[a.index("--tools") + 1] == "" and "--strict-mcp-config" in a
    and a[a.index("--allowedTools") + 1] == "mcp__ignis" for a in argvs))
print("runner-resumes-session", "--resume" not in argvs[0]
      and argvs[1][argvs[1].index("--resume") + 1] == "brain-s1")
print("runner-delivers-notes-once", "APPROVED" in raw[0] and "APPROVED" not in raw[1])
os.environ["FAKE_REPLY"] = "(nothing to report)"
r3 = subprocess.run([sys.executable, sys.argv[1] + "/scripts/ignis-brain.py", "run", "--", "x"],
                    text=True, capture_output=True).stdout.strip()
print("runner-quiet-reply", r3 == "(nothing to report)")
ctx = open(o.AGENTS_DIR + "/context.jsonl").read()
print("runner-writes-memory", "planning mind" in ctx and "get it done" in ctx)
PYEOF
)"
for k in brain-mutation-asks brain-cannot-redeem approval-runs-as-brain granted-after-streak \
         granted-runs-without-card other-project-still-asks elevation-never-learned \
         doomed-request-arms-nothing revoke-takes-it-back decline-resets-streak user-commands-ungated \
         follow-up-rounds-capped user-follow-up-unwatches mcp-tools-are-brain-ops mcp-mutations-need-reason \
         mcp-hides-token mcp-refuses-non-brain-op runner-replies runner-locks-down-claude \
         runner-resumes-session runner-delivers-notes-once runner-quiet-reply runner-writes-memory; do
    if grep -qx "$k True" <<<"$BR_OUT"; then ok "brain-$k"
    else bad "brain-$k" "$(grep "^$k " <<<"$BR_OUT" || tail -3 <<<"$BR_OUT")"; fi
done
# The router hands judgement to the brain and keeps plain commands plain.
R="$(python3 "$CTL" plan "check on the other agents and get any stuck ones moving again" 2>/dev/null)"
[ "$(jq -r .op <<<"$R")" = "brain.ask" ] \
    && [ "$(jq -r .args.request <<<"$R")" = "check on the other agents and get any stuck ones moving again" ] \
    && ok "brain-route-judgement" || bad "brain-route-judgement" "$(jq -c '{op,args}' <<<"$R")"
R="$(python3 "$CTL" plan "what can you do without asking me" 2>/dev/null)"
[ "$(jq -r .op <<<"$R")" = "authority.list" ] && ok "brain-route-authority" \
    || bad "brain-route-authority" "$(jq -c '{op,args}' <<<"$R")"
rm -rf "${BR_TMP:?}"

echo
printf '\033[1mResult: %d passed, %d failed\033[0m\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
