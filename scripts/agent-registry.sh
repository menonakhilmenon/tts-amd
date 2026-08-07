#!/usr/bin/env bash
# Machine-wide registry of coding-agent sessions, fed by the Claude Code
# hooks and the OpenCode plugin, read by the Ignis controller.
#
#   agent-registry.sh upsert <kind> <session_id> [key=value ...]
#   agent-registry.sh list            # all records as a JSON array
#   agent-registry.sh prune           # drop records not updated in 7 days
#   agent-registry.sh sweep           # zombie active states -> ended (12h)
#   agent-registry.sh private <kind> <session_id> [on|off]
#                                     # query (prints 1 or nothing) or set
#                                     # the hands-off mark for one session
#
# One JSON file per session under .voice/agents/registry/. Values are
# stored as strings; "updated" (epoch) and "kind"/"session_id" are managed
# automatically.
set -euo pipefail

REG_DIR="/var/mnt/hdd/tts-amd/.voice/agents/registry"
# Privacy marks live OUTSIDE the record they describe, and that is the whole
# point: `prune` deletes records after 7 days and `sweep` rewrites them, and
# a mark that said "never speak for this session" must not be able to
# evaporate as a side effect of either. One empty file per session, removed
# only by an explicit `private ... off`.
PRIV_DIR="/var/mnt/hdd/tts-amd/.voice/agents/private"
mkdir -p "$REG_DIR"

# The filename convention shared by the registry, the inbox and the privacy
# marks: <kind>-<session id>, with slashes made safe.
priv_file() { printf '%s/%s-%s' "$PRIV_DIR" "$1" "${2//\//_}"; }

cmd="${1:-}"
case "$cmd" in
    upsert)
        kind="$2"; sid="$3"; shift 3
        [ -n "$kind" ] && [ -n "$sid" ] || exit 1
        f="${REG_DIR}/${kind}-${sid//\//_}.json"
        cur="{}"
        [ -s "$f" ] && cur="$(cat "$f")"
        for kv in "$@"; do
            k="${kv%%=*}"; v="${kv#*=}"
            cur="$(jq --arg k "$k" --arg v "$v" '.[$k] = $v' <<<"$cur")"
        done
        jq --arg kind "$kind" --arg sid "$sid" --argjson now "$(date +%s)" \
            '.kind = $kind | .session_id = $sid | .updated = $now' <<<"$cur" > "${f}.tmp" \
            && mv "${f}.tmp" "$f"
        ;;
    list)
        jq -s '.' "$REG_DIR"/*.json 2>/dev/null || echo '[]'
        ;;
    prune)
        cutoff=$(( $(date +%s) - 7*24*3600 ))
        for f in "$REG_DIR"/*.json; do
            [ -f "$f" ] || continue
            upd="$(jq -r '.updated // 0' "$f" 2>/dev/null || echo 0)"
            [ "$upd" -lt "$cutoff" ] && rm -f "$f"
        done
        ;;
    sweep)
        # Zombie reconciliation: a "running"/"needs_input" record whose
        # updated timestamp is >SWEEP_H hours old has lost its process
        # (crashed terminal, killed session) — the hook that would have
        # moved it on will never fire. 2026-07-21: 11 sessions from the
        # 16th-19th were still "running" and 2 "needs_input" had waited
        # 12h+, polluting every status report. updated is preserved so
        # prune still retires the record on its original clock.
        cutoff=$(( $(date +%s) - ${SWEEP_H:-12}*3600 ))
        for f in "$REG_DIR"/*.json; do
            [ -f "$f" ] || continue
            st="$(jq -r '.status // ""' "$f" 2>/dev/null)"
            case "$st" in running|needs_input) ;; *) continue ;; esac
            upd="$(jq -r '.updated // 0' "$f" 2>/dev/null || echo 0)"
            [ "$upd" -ge "$cutoff" ] && continue
            jq --arg was "$st" '.status = "ended" | .swept = ("stale-" + $was)' \
                "$f" > "${f}.tmp" && mv "${f}.tmp" "$f"
        done
        ;;
    private)
        kind="$2"; sid="$3"; set="${4:-}"
        [ -n "$kind" ] && [ -n "$sid" ] || exit 1
        f="$(priv_file "$kind" "$sid")"
        case "$set" in
            on)
                mkdir -p "$PRIV_DIR"
                printf 'marked %s\n' "$(date '+%F %T')" > "$f"
                # Retroactive: whatever the session said BEFORE it was marked
                # is still sitting in its record, and "leave this one alone"
                # plainly means that too. The hooks stop recording from here
                # on; this clears what they already wrote. The lifecycle
                # fields (dir/status/updated) stay — the panel still shows the
                # session, it just has nothing to quote.
                r="${REG_DIR}/${kind}-${sid//\//_}.json"
                if [ -s "$r" ]; then
                    jq 'del(.last_message, .last_reply)' "$r" > "${r}.tmp" \
                        && mv -f "${r}.tmp" "$r"
                fi
                # An instruction queued but not yet delivered is withdrawn for
                # the same reason (the Stop hook drops it too, but that only
                # fires if the session ever finishes another turn).
                rm -f "/var/mnt/hdd/tts-amd/.voice/agents/inbox/${kind}-${sid//\//_}.json"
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
    *)
        echo "Usage: agent-registry.sh upsert|list|prune|sweep|private ..." >&2
        exit 1
        ;;
esac
