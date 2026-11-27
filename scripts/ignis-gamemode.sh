#!/usr/bin/env bash
# ignis-gamemode — hand the GPU to a game, and hand it back afterwards.
#
#   ignis-gamemode on      pause Ignis + unload every model from VRAM
#   ignis-gamemode off     restore Ignis exactly as it was, warm the LLM
#   ignis-gamemode toggle  flip between the two (shell alias: ignis-toggle)
#   ignis-gamemode status  show what's paused / loaded
#
# Why: a game + the resident models thrash amdgpu eviction (kfd_restore_wq
# pegged, Qwen 53 -> 1.1 tok/s, TTS 6x slower = choppy speech, 2026-07-18).
# There is no useful middle ground on a 16 GiB card — either the models are
# resident or the game is.
#
# "on" also stops hands-free listening and parks voicemode: with the models
# gone every reply would be a cold load, and game audio through the room mic
# is exactly the media noise the clarifier gates exist for.
set -euo pipefail

REPO_DIR="/home/akhil/tts-amd"
STATE="${REPO_DIR}/.voice/gamemode.state"
OLLAMA_BIN="${HOME}/.local/bin/ollama"
OLLAMA_HOST_PORT="8000"

# Same env wrapper as scripts/ollama.sh — the HSA/HIP overrides that other
# tools need confuse this ollama build's ROCm runtime.
ollama_cmd() {
    env -u HSA_OVERRIDE_GFX_VERSION -u HIP_VISIBLE_DEVICES \
        OLLAMA_HOST="localhost:${OLLAMA_HOST_PORT}" \
        "$OLLAMA_BIN" "$@"
}

ollama_up() {
    curl -sf "http://localhost:${OLLAMA_HOST_PORT}/api/tags" >/dev/null 2>&1
}

loaded_models() {
    ollama_up || return 0
    ollama_cmd ps 2>/dev/null | tail -n +2 | awk 'NF {print $1}'
}

do_on() {
    if [ -f "$STATE" ]; then
        echo "gamemode: already ON (since $(head -1 "$STATE"))"
        return 0
    fi

    local was_handsfree="no" was_voicemode="no"
    systemctl --user is-active --quiet ignis-handsfree.service && was_handsfree="yes"
    [ -f "${HOME}/.config/voicemode/enabled" ] && was_voicemode="yes"

    # Record prior state first so a crash mid-pause is still restorable.
    # tmp+mv keeps it whole (and never truncate-opens a file another
    # process might hold — ntfs3 rule).
    local tmp="${STATE}.$$"
    {
        date "+%Y-%m-%d %H:%M:%S"
        echo "handsfree=${was_handsfree}"
        echo "voicemode=${was_voicemode}"
    } > "$tmp"
    mv -f "$tmp" "$STATE"

    if [ "$was_handsfree" = "yes" ]; then
        systemctl --user stop ignis-handsfree.service
        echo "  hands-free listener stopped"
    fi
    if [ "$was_voicemode" = "yes" ]; then
        "${REPO_DIR}/voicemode" off >/dev/null
        echo "  voicemode parked"
    fi

    local m unloaded=0
    for m in $(loaded_models); do
        ollama_cmd stop "$m" 2>/dev/null || true
        echo "  unloaded ${m}"
        unloaded=$((unloaded + 1))
    done
    [ "$unloaded" -eq 0 ] && echo "  no ollama models were loaded"

    # The SNAC vocoder daemon holds GPU memory too; agentspeak re-spawns
    # it on demand. Split pattern so our own cmdline can never match.
    local a='speak.py' q='qtts.py' p='pocket.py'
    if pkill -f "$a serve" 2>/dev/null; then
        echo "  SNAC daemon stopped"
    fi
    if pkill -f "$q serve" 2>/dev/null; then
        echo "  Qwen3-TTS voice daemon stopped"
    fi
    if pkill -f "$p serve" 2>/dev/null; then
        echo "  Pocket TTS voice daemon stopped"
    fi

    echo "gamemode: ON — GPU is yours. 'ignis-gamemode off' when done."
}

do_off() {
    if [ ! -f "$STATE" ]; then
        echo "gamemode: was not on"
        return 0
    fi
    local was_handsfree was_voicemode
    was_handsfree=$(grep -c '^handsfree=yes$' "$STATE" || true)
    was_voicemode=$(grep -c '^voicemode=yes$' "$STATE" || true)
    rm -f "$STATE"

    if [ "$was_voicemode" = "1" ]; then
        "${REPO_DIR}/voicemode" on >/dev/null
        echo "  voicemode restored"
    fi
    if [ "$was_handsfree" = "1" ]; then
        systemctl --user start ignis-handsfree.service
        echo "  hands-free listener started"
    fi

    # Warm the LLM through the canonical call path (llm.sh carries the
    # num_ctx/num_gpu that keep Qwen+TTS co-resident — warming with any
    # other options would just force a reload on the first real call).
    if ollama_up; then
        echo "  warming Qwen (first reply after a game is otherwise ~30s)..."
        # shellcheck source=llm.sh
        . "${REPO_DIR}/scripts/llm.sh"
        llm_run_local "Reply with the single word: ready" 0.2 120 >/dev/null 2>&1 \
            && echo "  Qwen resident again" \
            || echo "  warm-up call failed — first voice command will cold-load"
    else
        echo "  ollama is not running — start it with: scripts/ollama.sh start"
    fi

    echo "gamemode: OFF — Ignis restored"
}

do_status() {
    if [ -f "$STATE" ]; then
        echo "gamemode: ON (since $(head -1 "$STATE"))"
    else
        echo "gamemode: OFF"
    fi
    systemctl --user is-active --quiet ignis-handsfree.service \
        && echo "  hands-free: listening" || echo "  hands-free: stopped"
    "${REPO_DIR}/voicemode" status | sed 's/^/  /'
    if ollama_up; then
        local models
        models=$(loaded_models)
        if [ -n "$models" ]; then
            echo "  VRAM-resident models:"
            # shellcheck disable=SC2086
            printf '    %s\n' $models
        else
            echo "  VRAM-resident models: none"
        fi
    else
        echo "  ollama: not running"
    fi
}

case "${1:-status}" in
    on)     do_on ;;
    off)    do_off ;;
    toggle) if [ -f "$STATE" ]; then do_off; else do_on; fi ;;
    status) do_status ;;
    *)
        echo "Usage: $(basename "$0") on|off|toggle|status" >&2
        exit 1
        ;;
esac
