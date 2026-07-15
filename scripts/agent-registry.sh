#!/usr/bin/env bash
# Machine-wide registry of coding-agent sessions, fed by the Claude Code
# hooks and the OpenCode plugin, read by the Ignis controller.
#
#   agent-registry.sh upsert <kind> <session_id> [key=value ...]
#   agent-registry.sh list            # all records as a JSON array
#   agent-registry.sh prune           # drop records not updated in 7 days
#
# One JSON file per session under .voice/agents/registry/. Values are
# stored as strings; "updated" (epoch) and "kind"/"session_id" are managed
# automatically.
set -euo pipefail

REG_DIR="/var/mnt/hdd/tts-amd/.voice/agents/registry"
mkdir -p "$REG_DIR"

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
    *)
        echo "Usage: agent-registry.sh upsert|list|prune ..." >&2
        exit 1
        ;;
esac
