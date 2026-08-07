#!/usr/bin/env bash
# Machine-wide registry of coding-agent sessions, fed by the Claude Code
# hooks and the OpenCode plugin, read by the Ignis controller.
#
#   agent-registry.sh upsert <kind> <session_id> [key=value ...]
#   agent-registry.sh list            # all records as a JSON array
#   agent-registry.sh prune           # retire records not updated in 7 days
#   agent-registry.sh sweep           # zombie active states -> ended
#   agent-registry.sh retire <kind> <session_id>
#                                     # set one record aside by hand
#   agent-registry.sh retired         # what has been set aside, as JSON
#   agent-registry.sh maintain        # the one entry point a timer calls
#   agent-registry.sh doctor          # report debris, change nothing
#   agent-registry.sh private <kind> <session_id> [on|off]
#                                     # query (prints 1 or nothing) or set
#                                     # the hands-off mark for one session
#   agent-registry.sh private-list    # every mark, joined to its record
#   agent-registry.sh private-reap    # retire marks whose session is long gone
#
# One JSON file per session under .voice/agents/registry/. Values are
# stored as strings; "updated" (epoch) and "kind"/"session_id" are managed
# automatically.
#
# THIS SCRIPT IS THE SOLE WRITER. `ignis_agents.py` and everything that
# imports it are pure readers and take no lock — every write here is
# tmp+rename, and rename is atomic, so a reader sees the old record whole or
# the new one whole. Anything that wants to WRITE goes through this script.
set -euo pipefail

# Everything below hangs off one root. The default is the real, machine-wide
# path because the hooks that call this script know only that; the override
# exists so the validation suite can exercise locking, pruning and reaping
# against a scratch directory instead of the live registry. Deliberately a
# DIFFERENT variable from ignis_agents.py's IGNIS_AGENTS_DIR, which redirects
# only the mutable job state — this one moves the machine-wide records too,
# which is exactly what a test wants and exactly what a hook must not do.
AGENTS_ROOT="${IGNIS_REGISTRY_ROOT:-/var/mnt/hdd/tts-amd/.voice/agents}"

REG_DIR="${AGENTS_ROOT}/registry"
# Privacy marks live OUTSIDE the record they describe, and that is the whole
# point: `prune` retires records after 7 days and `sweep` rewrites them, and
# a mark that said "never speak for this session" must not be able to
# evaporate as a side effect of either. One empty file per session, removed
# only by an explicit `private ... off` or by `private-reap` long after the
# session it names has ceased to exist anywhere.
PRIV_DIR="${AGENTS_ROOT}/private"
# Record locks live outside the record for the same reason, plus one of
# their own. flock(2) binds to the INODE, and every write here REPLACES the
# inode (tmp + mv — the ntfs3 rule). A lock taken on the record file itself
# would still be held on a file nobody points at any more the instant the
# first writer renamed, and the next writer would flock a different inode
# entirely: mutual exclusion that silently isn't.
LOCK_DIR="${AGENTS_ROOT}/locks"
# Aged-out records. `prune` moves them here rather than deleting: 2026-08-07
# was the first time prune had ever run (nothing invoked it), and it faced a
# 23-day backlog of 116 records. Deleting three weeks of history on the
# strength of a cutoff nobody had ever exercised is not a thing to do once,
# let alone every ten minutes. Retired records are deleted after RETIRE_D.
RETIRED_DIR="${AGENTS_ROOT}/retired"
# Records that would not parse. Quarantined, never deleted, because they are
# the only evidence of how they got that way — see the .tmp note in `prune`.
BAD_DIR="${AGENTS_ROOT}/registry-bad"
# Where this script explains itself: lock timeouts, unreadable records,
# quarantines, reaped marks. Nothing else writes here, and the panel's
# "unreadable" count is the pointer that sends you to it.
ERR_LOG="${AGENTS_ROOT}/registry.log"
mkdir -p "$REG_DIR" "$LOCK_DIR"

reg_log() {
    # Rotate by rename, never truncate (ntfs3); one previous generation.
    # Same rule as opencode-health.sh:21.
    [ "$(stat -c%s "$ERR_LOG" 2>/dev/null || echo 0)" -gt 1000000 ] \
        && mv -f "$ERR_LOG" "${ERR_LOG}.1" 2>/dev/null || true
    printf '[%s] %s\n' "$(date '+%F %T')" "$1" >> "$ERR_LOG" 2>/dev/null || true
}

# The filename convention shared by the registry, the inbox, the privacy
# marks and the locks: <kind>-<session id>, with slashes made safe. Keeping
# all four identical is what lets bash and Python agree on a lock path
# without either of them having to hash anything.
safe_id()   { printf '%s' "${1//\//_}"; }
priv_file() { printf '%s/%s-%s' "$PRIV_DIR" "$1" "$(safe_id "$2")"; }
rec_file()  { printf '%s/%s-%s.json' "$REG_DIR" "$1" "$(safe_id "$2")"; }
lock_file() { printf '%s/%s-%s.lock' "$LOCK_DIR" "$1" "$(safe_id "$2")"; }

# The lock belonging to a record we found by globbing, without re-parsing
# kind/sid back out of it: registry/<name>.json -> locks/<name>.lock.
lock_for_path() {
    local n; n="$(basename "$1")"
    printf '%s/%s.lock' "$LOCK_DIR" "${n%.json}"
}

# How long a write may wait for the lock. Two different numbers because two
# different callers: `upsert` runs inside claude-stop-hook.sh on EVERY agent
# turn and must never be the reason a session stalls, while maintenance runs
# on a timer and can afford to be patient.
LOCK_W="${REG_LOCK_W:-2}"
LOCK_W_MAINT="${REG_LOCK_W_MAINT:-10}"

cmd="${1:-}"
case "$cmd" in
    upsert)
        kind="$2"; sid="$3"; shift 3
        [ -n "$kind" ] && [ -n "$sid" ] || exit 1
        f="$(rec_file "$kind" "$sid")"
        (
            # -w 2, and we write ANYWAY on timeout. Before 2026-08-07 this
            # was unlocked last-writer-wins, so proceeding unlocked is no
            # worse than the behaviour it replaces, whereas dropping the
            # write loses the status transition the lock exists to protect
            # and waiting stalls a Claude Code turn. The lock is purely a
            # lost-update mechanism and carries NO safety obligation — the
            # ntfs3 safety comes from the unique tmp name below. That
            # decoupling is what makes "give up and write anyway" defensible.
            flock -w "$LOCK_W" 9 || reg_log "lock timeout, writing unlocked: $f"

            cur="{}"
            if [ -s "$f" ]; then
                cur="$(cat "$f")"
                # A record that will not parse is debris. Start clean rather
                # than losing this write too; `prune` quarantines the file
                # itself and the panel counts it meanwhile.
                if ! jq -e . >/dev/null 2>&1 <<<"$cur"; then
                    reg_log "unreadable record, starting fresh: $f"
                    cur="{}"
                fi
            fi

            # Fail CLOSED on the privacy mark, HERE, in the sole writer —
            # not in each of the five callers. `private ... on` writes the
            # mark and then scrubs the record; a hook that read the mark
            # microseconds earlier would otherwise put the text straight
            # back afterwards. An ALLOWLIST, not a denylist, so a field
            # added next year is private-safe without anyone remembering to
            # think about it. dir and status are the lifecycle: the panel
            # still shows a private session, it just has nothing to quote.
            priv=0
            [ -e "$(priv_file "$kind" "$sid")" ] && priv=1

            for kv in "$@"; do
                k="${kv%%=*}"; v="${kv#*=}"
                if [ "$priv" -eq 1 ]; then
                    case "$k" in
                        dir|status) ;;
                        *) continue ;;
                    esac
                fi
                cur="$(jq --arg k "$k" --arg v "$v" '.[$k] = $v' <<<"$cur")"
            done

            # Per-PROCESS tmp name. Two concurrent writers used to open the
            # same "${f}.tmp" with O_TRUNC, which is the ntfs3 D-state
            # pattern verbatim — and it has already happened here twice:
            # .voice/agents/registry/ held two 155/158-byte all-NUL .tmp
            # files from 2026-07-19 and 2026-07-30 whose target records
            # never appeared. Two sessions lost, silently, weeks apart.
            t="${f}.$$.tmp"
            if jq --arg kind "$kind" --arg sid "$sid" --argjson now "$(date +%s)" \
                '.kind = $kind | .session_id = $sid | .updated = $now' \
                <<<"$cur" > "$t"; then
                mv -f "$t" "$f"
            else
                rm -f "$t"
                reg_log "upsert failed to render: $f"
            fi
        ) 9>>"$(lock_file "$kind" "$sid")"
        ;;
    list)
        # Fast path first: one jq for the whole directory. But `jq -s` is
        # all-or-nothing — a single record with a parse error (a truncated
        # write, a bad hand-edit) makes the WHOLE registry come back as `[]`,
        # which every consumer takes at face value. Fall back to reading them
        # one at a time and dropping only what is actually broken.
        jq -s '.' "$REG_DIR"/*.json 2>/dev/null \
            || { for f in "$REG_DIR"/*.json; do
                     # `|| true` on BOTH, and not a single `&&` chain: under
                     # `set -e` a failing `&&` list is the loop body's last
                     # command, so the first unreadable record would kill the
                     # subshell and take every record after it with it —
                     # turning a fallback that exists to survive one bad file
                     # into a slower way of returning nothing.
                     [ -f "$f" ] || continue
                     jq -c . "$f" 2>/dev/null || true
                 done | jq -s '.'; }
        ;;
    prune)
        cutoff=$(( $(date +%s) - ${PRUNE_D:-7}*24*3600 ))
        for f in "$REG_DIR"/*.json; do
            [ -f "$f" ] || continue
            if ! upd="$(jq -r '.updated // 0' "$f" 2>/dev/null)"; then
                # Quarantine, never delete — and note that the OLD prune did
                # delete these: `jq ... || echo 0` made an unreadable record
                # look infinitely old, so the one file that could explain a
                # corruption was always the first thing destroyed.
                mkdir -p "$BAD_DIR"
                mv -f "$f" "${BAD_DIR}/$(basename "$f").$(date +%s)" 2>/dev/null || true
                reg_log "quarantined unreadable record: $f"
                continue
            fi
            case "$upd" in ''|*[!0-9]*) upd=0 ;; esac
            [ "$upd" -lt "$cutoff" ] || continue
            mkdir -p "$RETIRED_DIR"
            (
                flock -w "$LOCK_W_MAINT" 9 || exit 0
                # Deliberately NOT re-checking the age inside the lock. An
                # upsert could have landed between the read and the lock, in
                # which case we retire a record a session just refreshed —
                # and its very next hook writes it straight back. Self-
                # healing, and cheaper than another jq per record per pass.
                mv -f "$f" "$RETIRED_DIR/" 2>/dev/null || true
                # The lock goes only with the record it belongs to, and only
                # for a record 7+ days dead. A live session's lock is never
                # unlinked, so nobody can ever end up flocking two different
                # inodes for the same record.
                rm -f "$(lock_for_path "$f")"
            ) 9>>"$(lock_for_path "$f")" || true
        done
        # Debris from writers that died between jq and mv. +60 min so a tmp
        # belonging to a writer running RIGHT NOW is never touched.
        find "$REG_DIR" -maxdepth 1 -name '*.tmp' -mmin +60 -delete 2>/dev/null || true
        # The second, much longer clock: retired records are finally deleted
        # here. Nothing else deletes a record, ever.
        find "$RETIRED_DIR" -maxdepth 1 -name '*.json' -mtime "+${RETIRE_D:-90}" \
            -delete 2>/dev/null || true
        # Locks outlive the records they guarded whenever a record left by a
        # route other than prune (`retire`, a hand-deletion). Removing one is
        # only safe while NO record for it exists in either directory — a
        # live session always has its record in registry/, so this can never
        # unlink a lock somebody is about to take. flock never updates mtime,
        # so the file's age says when the session was first seen, not when it
        # was last used; the record's absence is the whole test.
        for l in "$LOCK_DIR"/*.lock; do
            [ -f "$l" ] || continue
            n="$(basename "$l")"; n="${n%.lock}"
            [ -f "${REG_DIR}/${n}.json" ] && continue
            [ -f "${RETIRED_DIR}/${n}.json" ] && continue
            rm -f "$l"
        done
        ;;
    retire)
        # One record, set aside by hand — what the panel's dismiss action
        # calls. Same destination as prune, so there is one place records go
        # and one place they come back from.
        kind="$2"; sid="$3"
        [ -n "$kind" ] && [ -n "$sid" ] || exit 1
        f="$(rec_file "$kind" "$sid")"
        [ -f "$f" ] || exit 0
        mkdir -p "$RETIRED_DIR"
        (
            flock -w "$LOCK_W_MAINT" 9 || exit 0
            mv -f "$f" "$RETIRED_DIR/" 2>/dev/null || true
        ) 9>>"$(lock_file "$kind" "$sid")" || true
        reg_log "retired by request: $f"
        ;;
    retired)
        jq -s '.' "$RETIRED_DIR"/*.json 2>/dev/null \
            || { for f in "$RETIRED_DIR"/*.json; do
                     [ -f "$f" ] && jq -c . "$f" 2>/dev/null
                 done | jq -s '.'; }
        ;;
    sweep)
        # Zombie reconciliation: a "running"/"needs_input" record whose
        # updated timestamp is >SWEEP_H hours old has lost its process
        # (crashed terminal, killed session) — the hook that would have
        # moved it on will never fire. 2026-07-21: 11 sessions from the
        # 16th-19th were still "running" and 2 "needs_input" had waited
        # 12h+, polluting every status report. updated is preserved so
        # prune still retires the record on its original clock.
        #
        # 2026-08-07: `idle` joins the list, on a longer clock of its own.
        # An idle record is a terminal nobody has typed in yet, so it is not
        # obviously a zombie — but past a day every consumer already ignores
        # it (the widest window anywhere is _live_sessions' 12h), so all it
        # can do is lie. And sweeping it is safe in a way sweeping "running"
        # is not: if that session IS alive, its very next Stop hook writes
        # "idle" straight back. Being wrong here costs nothing and heals
        # itself on the next turn.
        now="$(date +%s)"
        cut_active=$(( now - ${SWEEP_H:-12}*3600 ))
        cut_idle=$(( now - ${SWEEP_IDLE_H:-24}*3600 ))
        for f in "$REG_DIR"/*.json; do
            [ -f "$f" ] || continue
            st="$(jq -r '.status // ""' "$f" 2>/dev/null)" || continue
            case "$st" in
                running|needs_input) cutoff=$cut_active ;;
                idle)                cutoff=$cut_idle ;;
                *) continue ;;
            esac
            upd="$(jq -r '.updated // 0' "$f" 2>/dev/null || echo 0)"
            case "$upd" in ''|*[!0-9]*) continue ;; esac
            [ "$upd" -ge "$cutoff" ] && continue
            (
                flock -w "$LOCK_W_MAINT" 9 || exit 0
                t="${f}.$$.tmp"
                if jq --arg was "$st" \
                    '.status = "ended" | .swept = ("stale-" + $was)' "$f" > "$t"; then
                    mv -f "$t" "$f"
                else
                    rm -f "$t"
                fi
            ) 9>>"$(lock_for_path "$f")" || true
        done
        ;;
    maintain)
        # The one entry point a scheduler should call. `sweep` is cheap and
        # runs every pass; `prune` walks every record and forks jq per file,
        # so it is gated to hourly by a stamp file.
        #
        # 2026-08-07: prune had NEVER run — nothing in the repo invoked it —
        # and the registry had grown to 116 records, the oldest 23 days past
        # a 7-day cutoff. `sweep` was wired up (opencode-health.sh) and
        # `prune` simply was not. This subcommand exists so that the cadence
        # policy lives with the tool instead of in the caller, and so the
        # next thing that needs doing periodically has an obvious home.
        "$0" sweep
        STAMP="${AGENTS_ROOT}/.prune-stamp"
        last="$(stat -c %Y "$STAMP" 2>/dev/null || echo 0)"
        if [ $(( $(date +%s) - last )) -ge "${PRUNE_EVERY_S:-3600}" ]; then
            # touch, not `> stamp`: rewriting a fixed path from concurrent
            # timer runs is the ntfs3 truncate hazard in miniature.
            touch "$STAMP"
            "$0" prune
            "$0" private-reap
        fi
        ;;
    doctor)
        # Reports debris. Changes nothing — this is what you run when the
        # panel says "N unreadable" and you want to know what it means.
        bad=0; unreadable=()
        for f in "$REG_DIR"/*.json; do
            [ -f "$f" ] || continue
            jq -e . >/dev/null 2>&1 < "$f" || { bad=$((bad+1)); unreadable+=("$f"); }
        done
        orphan_locks=0
        for l in "$LOCK_DIR"/*.lock; do
            [ -f "$l" ] || continue
            n="$(basename "$l")"; n="${n%.lock}"
            [ -f "${REG_DIR}/${n}.json" ] || [ -f "${RETIRED_DIR}/${n}.json" ] \
                || orphan_locks=$((orphan_locks+1))
        done
        orphan_marks=0
        for m in "$PRIV_DIR"/*; do
            [ -f "$m" ] || continue
            n="$(basename "$m")"
            [ -f "${REG_DIR}/${n}.json" ] || [ -f "${RETIRED_DIR}/${n}.json" ] \
                || orphan_marks=$((orphan_marks+1))
        done
        jq -n --argjson records "$(ls -1 "$REG_DIR"/*.json 2>/dev/null | wc -l)" \
              --argjson unreadable "$bad" \
              --argjson stray_tmp "$(ls -1 "$REG_DIR"/*.tmp 2>/dev/null | wc -l)" \
              --argjson retired "$(ls -1 "$RETIRED_DIR"/*.json 2>/dev/null | wc -l)" \
              --argjson quarantined "$(ls -1 "$BAD_DIR"/* 2>/dev/null | wc -l)" \
              --argjson marks "$(ls -1 "$PRIV_DIR"/* 2>/dev/null | wc -l)" \
              --argjson orphan_locks "$orphan_locks" \
              --argjson orphan_marks "$orphan_marks" \
              --arg files "$(printf '%s\n' "${unreadable[@]:-}")" \
              '{records: $records, unreadable: $unreadable,
                unreadable_files: ($files | split("\n") | map(select(. != ""))),
                stray_tmp: $stray_tmp, retired: $retired,
                quarantined: $quarantined, marks: $marks,
                orphan_locks: $orphan_locks, orphan_marks: $orphan_marks}'
        ;;
    private)
        kind="$2"; sid="$3"; set="${4:-}"
        [ -n "$kind" ] && [ -n "$sid" ] || exit 1
        f="$(priv_file "$kind" "$sid")"
        case "$set" in
            on)
                mkdir -p "$PRIV_DIR"
                # tmp+rename, not `> "$f"`. validate-ignis.sh marks the same
                # session twice, and two concurrent `private on` calls on one
                # fixed path is the O_TRUNC hazard again.
                printf 'marked %s\n' "$(date '+%F %T')" > "${f}.$$.tmp" \
                    && mv -f "${f}.$$.tmp" "$f"
                # Retroactive: whatever the session said BEFORE it was marked
                # is still sitting in its record, and "leave this one alone"
                # plainly means that too. The hooks stop recording from here
                # on (and since 2026-08-07 `upsert` refuses the text fields
                # outright, so it no longer matters whether they remember to
                # check); this clears what they already wrote. The lifecycle
                # fields (dir/status/updated) stay — the panel still shows
                # the session, it just has nothing to quote.
                r="$(rec_file "$kind" "$sid")"
                if [ -s "$r" ]; then
                    (
                        # Under the record lock: this is a read-modify-write
                        # on the same file upsert writes, and it used to race
                        # with one.
                        flock -w "$LOCK_W_MAINT" 9 || exit 0
                        t="${r}.$$.tmp"
                        if jq 'del(.last_message, .last_reply)' "$r" > "$t"; then
                            mv -f "$t" "$r"
                        else
                            rm -f "$t"
                        fi
                    ) 9>>"$(lock_file "$kind" "$sid")" || true
                fi
                # An instruction queued but not yet delivered is withdrawn for
                # the same reason (the Stop hook drops it too, but that only
                # fires if the session ever finishes another turn).
                rm -f "${AGENTS_ROOT}/inbox/${kind}-$(safe_id "$sid").json"
                ;;
            off)
                rm -f "$f"
                ;;
            "")
                # Query. Prints 1 or nothing, and always exits 0 — callers
                # test the output, so a missing mark is not an error.
                [ -e "$f" ] && echo 1
                ;;
            *)
                echo "Usage: agent-registry.sh private <kind> <sid> [on|off]" >&2
                exit 1
                ;;
        esac
        ;;
    private-list)
        # A separate verb, not `private list` — that would parse as
        # kind=list, and shadowing a legitimate kind name is a bad trade for
        # one word. A mark is only meaningful alongside the session it
        # names, so join to the record: `record: null` means the registry
        # entry has been retired out from under it, which is what
        # `private-reap` eventually acts on.
        for m in "$PRIV_DIR"/*; do
            [ -f "$m" ] || continue
            n="$(basename "$m")"
            # Split on the FIRST hyphen: kinds are `claude` and `opencode`,
            # neither of which contains one, and session ids are UUIDs which
            # do. A kind with a hyphen would mis-split here.
            k="${n%%-*}"; s="${n#*-}"
            r="${REG_DIR}/${n}.json"
            [ -f "$r" ] || r="${RETIRED_DIR}/${n}.json"
            jq -n --arg kind "$k" --arg sid "$s" \
                  --argjson marked "$(stat -c %Y "$m" 2>/dev/null || echo 0)" \
                  --argjson rec "$(jq -c '{dir, status, updated}' "$r" 2>/dev/null || echo null)" \
                  '{kind: $kind, session_id: $sid, marked: $marked, record: $rec}'
        done | jq -s '.'
        ;;
    private-reap)
        # A mark may be retired ONLY when two independent clocks agree its
        # session is gone: no record for it anywhere (neither live nor
        # retired), AND the mark itself older than PRIV_KEEP_D days.
        #
        # Two clocks, not one, because getting this wrong is the worst bug
        # this file could have: a mark reaped a moment too early turns a
        # session the user asked Ignis to leave alone back into one he
        # speaks for. The asymmetry is total — an extra empty file costs
        # nothing at all — so the default outlives the retired record it
        # describes rather than merely matching it.
        cutoff=$(( $(date +%s) - ${PRIV_KEEP_D:-90}*24*3600 ))
        for m in "$PRIV_DIR"/*; do
            [ -f "$m" ] || continue
            n="$(basename "$m")"
            [ -f "${REG_DIR}/${n}.json" ] && continue
            [ -f "${RETIRED_DIR}/${n}.json" ] && continue
            [ "$(stat -c %Y "$m" 2>/dev/null || echo 0)" -lt "$cutoff" ] || continue
            rm -f "$m"
            reg_log "reaped orphaned privacy mark: $n"
        done
        ;;
    *)
        echo "Usage: agent-registry.sh upsert|list|prune|sweep|retire|retired|maintain|doctor|private|private-list|private-reap ..." >&2
        exit 1
        ;;
esac
