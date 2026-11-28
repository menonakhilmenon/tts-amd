#!/usr/bin/env bash
# Runs one Ignis-dispatched agent job to completion and records the outcome.
# Spawned detached (own session) by ignis-ctl.py:
#
#   ignis-job.sh <jobfile.json>                 run the job's prompt
#   ignis-job.sh <jobfile.json> continue "..."  follow-up on the job's session
#
# Completion is announced by the existing voice integrations (Claude Stop
# hook / OpenCode plugin); this script only speaks on failure.
set -uo pipefail
export PATH="$PATH:$HOME/.local/bin:$HOME/.opencode/bin:/home/linuxbrew/.linuxbrew/bin"

REPO_DIR="/home/akhil/tts-amd"
JOB="$1"
MODE="${2:-run}"
EXTRA="${3:-}"

field() { jq -r ".$1 // empty" "$JOB"; }
upd() {  # upd '<jq filter>' [--arg k v ...]
    # tmp must live NEXT TO the job file: a default-$TMPDIR mktemp makes
    # the mv a cross-filesystem copy+unlink, not an atomic rename, and
    # load_jobs can read a half-written file.
    local tmp; tmp="$(mktemp "${JOB}.XXXXXX.tmp")"
    jq "$@" "$JOB" > "$tmp" && mv -f "$tmp" "$JOB"
}

ID="$(field id)"
AGENT="$(field agent)"
DIR="$(field dir)"
SID="$(field session_id)"
NAME="$(field name)"
LABEL="${NAME:-task ${ID}}"
if [ "$MODE" = "continue" ]; then PROMPT="$EXTRA"; else PROMPT="$(field prompt)"; fi
LOG="${JOB%.json}.log"
# A task the brain is following (job.brain_watch, set when the brain starts
# or follows it up): the brain reviews the outcome and speaks for it, so the
# agent's own narration (Stop hook / OpenCode plugin) and the failure line
# below stay quiet, and the brain is woken when the task ends.
WATCH="$(jq -r '.brain_watch // false' "$JOB")"
if [ "$WATCH" = "true" ]; then
    export IGNIS_QUIET=1 OPENCODE_TTS_DISABLE=1
fi
wake_brain() {
    [ "$WATCH" = "true" ] || return 0
    setsid -f python3 "${REPO_DIR}/scripts/ignis-brain.py" wake --job "$ID" \
        >/dev/null 2>&1 </dev/null || true
}

upd --argjson pid "$$" --argjson now "$(date +%s)" \
    '.pid = $pid | .status = "running" | .updated = $now'

# Append a task event to Ignis's conversation history and mark this task
# as the one under discussion — the user's next words likely refer to it.
# IGNIS_AGENTS_DIR redirects state for validation runs (see ignis-ctl.py).
AGENTS_DIR="${IGNIS_AGENTS_DIR:-${REPO_DIR}/.voice/agents}"
context_event() {
    jq -nc --arg e "$1" --argjson ts "$(date +%s)" '{ts: $ts, event: $e}' \
        >> "${AGENTS_DIR}/context.jsonl" 2>/dev/null || true
    # Never `>` focus.json directly: ignis-ctl writes it too, and two
    # concurrent O_TRUNC opens on this ntfs3 disk wedge the inode in
    # D-state. Fresh same-dir tmp + rename instead.
    local ftmp
    if ftmp="$(mktemp "${AGENTS_DIR}/focus.json.XXXXXX.tmp" 2>/dev/null)"; then
        jq -nc --argjson id "$ID" --argjson ts "$(date +%s)" '{job_id: $id, ts: $ts}' \
            > "$ftmp" 2>/dev/null && mv -f "$ftmp" "${AGENTS_DIR}/focus.json" 2>/dev/null \
            || rm -f "$ftmp" 2>/dev/null || true
    fi
}

fail() {
    upd --arg why "$1" --argjson now "$(date +%s)" \
        '.status = "failed" | .error = $why | .updated = $now'
    context_event "${LABEL} (task ${ID}, ${AGENT} on $(basename "$DIR")) FAILED: ${1}"
    if [ "$WATCH" = "true" ]; then
        wake_brain
    else
        setsid -f "${REPO_DIR}/agentspeak" --force --raw --source ignis -- \
            "I'm afraid ${LABEL} has failed. ${1}" >/dev/null 2>&1 </dev/null
    fi
    bash "${REPO_DIR}/scripts/notify-phone.sh" "Ignis" \
        "${LABEL} (task ${ID}) failed: ${1:0:150}" || true
    exit 1
}

cd "$DIR" 2>/dev/null || fail "Its project directory is missing."

RESULT=""
NEW_SID="$SID"
case "$AGENT" in
    claude)
        # Permission policy chosen by akhil: edits are autonomous; anything
        # elevated is denied unless the spoken command granted "full
        # permissions" (job.perm=full), which is the explicit user approval.
        PERM_MODE="acceptEdits"
        [ "$(field perm)" = "full" ] && PERM_MODE="bypassPermissions"
        args=(-p --output-format json --permission-mode "$PERM_MODE")
        [ -n "$SID" ] && args+=(--resume "$SID")
        OUT="$(claude "${args[@]}" -- "$PROMPT" </dev/null 2>>"$LOG")" \
            || fail "The claude call returned an error."
        RESULT="$(jq -r '.result // empty' <<<"$OUT" 2>/dev/null)"
        NEW_SID="$(jq -r '.session_id // empty' <<<"$OUT" 2>/dev/null)"
        [ -n "$NEW_SID" ] || NEW_SID="$SID"
        ;;
    opencode)
        if [ -n "$SID" ]; then
            OUT="$(opencode run -s "$SID" -- "$PROMPT" </dev/null 2>>"$LOG")" \
                || fail "The opencode call returned an error."
        else
            OUT="$(opencode run --title "ignis-job-${ID}" -- "$PROMPT" </dev/null 2>>"$LOG")" \
                || fail "The opencode call returned an error."
            NEW_SID="$(opencode session list --format json 2>/dev/null | jq -r \
                --arg t "ignis-job-${ID}" \
                '[.[] | select(.title == $t)] | sort_by(.created) | last | .id // empty')"
        fi
        RESULT="$(sed 's/\x1b\[[0-9;]*m//g' <<<"$OUT")"
        ;;
    *)
        fail "Unknown agent kind ${AGENT}."
        ;;
esac

[ -n "${RESULT// /}" ] || fail "It produced no reply."

upd --arg sid "$NEW_SID" --arg msg "${RESULT:0:4000}" --argjson now "$(date +%s)" \
    '.status = "done" | .session_id = $sid | .last_message = $msg | .updated = $now | del(.error)'

# Keep the machine-wide registry in the picture for status reports.
[ -n "$NEW_SID" ] && "${REPO_DIR}/scripts/agent-registry.sh" upsert "$AGENT" "$NEW_SID" \
    "dir=$DIR" "status=idle" "last_message=${RESULT:0:400}" >/dev/null 2>&1 || true

context_event "${LABEL} (task ${ID}, ${AGENT} on $(basename "$DIR")) finished: ${RESULT:0:200}"
wake_brain

# Phone push (KDE Connect or ntfy — no-op when neither is configured).
bash "${REPO_DIR}/scripts/notify-phone.sh" "Ignis" \
    "${LABEL} (task ${ID}, $(basename "$DIR")) finished: ${RESULT:0:150}" || true

exit 0
