#!/usr/bin/env bash
# duck.sh on|off — lower every other audio stream while Ignis speaks or the
# mic records; restore when done. Refcounted (speech inside a hands-free
# conversation nests) and self-healing: state older than 5 minutes is
# treated as a leak from a killed process and re-initialized.
#
# Our own playback is never ducked: paplay (the local path) AND any web
# browser — since the browser front-end (2026-08-07) Ignis's voice IS a
# browser sink-input, and ducking it is what made him "quiet while talking,
# then real loud towards the end" (2026-11-26): `on` dropped the tab to 30%
# (cubic: ~-31 dB) while he spoke, and the web server's `off` lands when the
# last slice is SENT, ~150 ms before the tail is played. A video in another
# tab no longer ducks; that is the price. DUCK_EXCLUDE_RE='' restores the old
# behaviour for a paplay-only machine.
set -uo pipefail

VOICE_DIR="/home/akhil/tts-amd/.voice"
STATE="${VOICE_DIR}/duck-state"      # lines: <sink-input-id> <volume-pct>
COUNT="${VOICE_DIR}/duck-count"
LOCK="${VOICE_DIR}/duck.lock"
DUCK_PCT="${DUCK_PCT:-30}"
DUCK_EXCLUDE="${DUCK_EXCLUDE:-paplay}"
DUCK_EXCLUDE_RE="${DUCK_EXCLUDE_RE-firefox|chrom|brave|vivaldi|msedge|microsoft edge|opera|librewolf|zen|epiphany|webkit}"
mkdir -p "$VOICE_DIR"

list_streams() {
    # -> "<id> <pct> <app>" per sink-input — app LAST, because names carry
    # spaces ("Google Chrome") and `read id pct app` keeps the rest intact.
    # NOTE: in `pactl list` output
    # the Volume line comes BEFORE application.name, so emit on the name
    # line, not the volume line.
    pactl list sink-inputs 2>/dev/null | awk '
        /^Sink Input #/ { id = substr($3, 2); vol = "" }
        /^[[:space:]]*Volume:/ && vol == "" {
            for (i = 1; i <= NF; i++) if ($i ~ /^[0-9]+%$/) { vol = $i; break }
            sub(/%/, "", vol)
        }
        /application\.name = / {
            app = $0; sub(/.*= "/, "", app); sub(/"$/, "", app)
            if (id != "" && vol != "") print id, vol, app
            id = ""
        }'
}

excluded() {
    [ "$1" = "$DUCK_EXCLUDE" ] && return 0
    [ -n "$DUCK_EXCLUDE_RE" ] || return 1
    local rc=1
    shopt -s nocasematch
    [[ "$1" =~ $DUCK_EXCLUDE_RE ]] && rc=0
    shopt -u nocasematch
    return $rc
}

do_on() {
    local n
    n="$(cat "$COUNT" 2>/dev/null || echo 0)"
    # Self-heal a leaked duck (process died between on and off).
    if [ "$n" -gt 0 ] && [ -f "$STATE" ] \
            && [ $(( $(date +%s) - $(stat -c %Y "$STATE") )) -gt 300 ]; then
        do_restore
        n=0
    fi
    if [ "$n" -eq 0 ]; then
        : > "$STATE"
        while read -r id pct app; do
            if excluded "$app"; then
                # Heal a browser left at EXACTLY the duck level: that is a
                # leaked duck stream-restore persisted (Chromium was found at
                # 0.027 = 0.3^3 on 2026-11-26), not a level anyone chose.
                [ "$pct" = "$DUCK_PCT" ] \
                    && pactl set-sink-input-volume "$id" "100%" 2>/dev/null
                continue
            fi
            [ "$pct" -le "$DUCK_PCT" ] && continue
            echo "$id $pct" >> "$STATE"
            pactl set-sink-input-volume "$id" "${DUCK_PCT}%" 2>/dev/null || true
        done < <(list_streams)
    fi
    echo $(( n + 1 )) > "$COUNT"
}

do_restore() {
    while read -r id pct; do
        pactl set-sink-input-volume "$id" "${pct}%" 2>/dev/null || true
    done < "$STATE" 2>/dev/null
    rm -f "$STATE"
    echo 0 > "$COUNT"
}

do_reset() {
    # Beyond restoring known state: heal ducks that stream-restore
    # PERSISTED from a killed ducker (the state file dies with the
    # process, but pactl volumes are remembered per app forever —
    # 2026-07-18: Discord voice and a game were found stuck at 30%
    # long after any duck). Any stream at exactly DUCK_PCT did not
    # choose that volume; deliberate user levels survive untouched.
    do_restore
    while read -r id pct app; do
        [ "$pct" = "$DUCK_PCT" ] \
            && pactl set-sink-input-volume "$id" "100%" 2>/dev/null
    done < <(list_streams)
    true
}

do_off() {
    local n
    n="$(cat "$COUNT" 2>/dev/null || echo 0)"
    if [ "$n" -le 1 ]; then
        do_restore
    else
        echo $(( n - 1 )) > "$COUNT"
    fi
}

(
    flock -w 5 9 || exit 0
    case "${1:-}" in
        on)  do_on ;;
        off) do_off ;;
        reset) do_reset ;;
        *) echo "Usage: duck.sh on|off|reset" >&2; exit 1 ;;
    esac
) 9>>"$LOCK"
