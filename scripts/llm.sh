# Shared helper: run a one-shot LLM prompt through a persistent OpenCode server.
# Source this file, then call: llm_run "<prompt>"
# Config via env: OPENCODE_PORT (default 4096), LLM_MODEL (default zai-coding-plan/glm-5.1)

OPENCODE_PORT="${OPENCODE_PORT:-4096}"
OPENCODE_URL="http://localhost:${OPENCODE_PORT}"
LLM_MODEL="${LLM_MODEL:-zai-coding-plan/glm-5.1}"
OPENCODE_LOG="${OPENCODE_LOG:-/var/mnt/hdd/tts-amd/.opencode-serve.log}"

ensure_opencode() {
    if curl -sf "${OPENCODE_URL}/global/health" >/dev/null 2>&1; then
        return 0
    fi
    echo "Starting OpenCode server on port ${OPENCODE_PORT}..." >&2
    # OPENCODE_TTS_DISABLE: this server handles our own summarize/ignisify
    # calls — the voice plugin must not speak those (infinite loop otherwise).
    OPENCODE_TTS_DISABLE=1 nohup opencode serve --port "${OPENCODE_PORT}" >"${OPENCODE_LOG}" 2>&1 &
    for _ in $(seq 1 30); do
        if curl -sf "${OPENCODE_URL}/global/health" >/dev/null 2>&1; then
            sleep 0.5
            return 0
        fi
        sleep 1
    done
    echo "ERROR: OpenCode server failed to start (check ${OPENCODE_LOG})" >&2
    return 1
}

# llm_run_local <prompt> — one-shot prompt against the LOCAL Ollama server
# (same GPU that runs Orpheus). Much faster than the cloud path and keeps
# summaries fully local. Prints nothing on failure.
OLLAMA_URL="${OLLAMA_URL:-http://localhost:8000}"
LOCAL_LLM_MODEL="${LOCAL_LLM_MODEL:-llama3.2:3b}"

llm_run_local() {
    curl -sf --max-time 60 "${OLLAMA_URL}/api/chat" -d "$(jq -n \
        --arg model "$LOCAL_LLM_MODEL" --arg prompt "$1" \
        '{model: $model, stream: false, options: {temperature: 0.6},
          messages: [{role: "user", content: $prompt}]}')" \
        | jq -r '.message.content // empty' 2>/dev/null
}

# llm_run <prompt> — prints the model's reply (ANSI stripped) to stdout.
# --agent oneshot (defined in ~/.config/opencode/opencode.jsonc): a
# TOOL-LESS agent. The default agent has bash, and GLM sometimes went
# agentic on prompt-shaped tasks — it literally ran `./speak` itself
# server-side (phantom speech, minutes-long stalls, 2026-07-16).
llm_run() {
    ensure_opencode || return 1
    opencode run \
        --attach "${OPENCODE_URL}" \
        --title "voicemode-internal" \
        --agent oneshot \
        -m "${LLM_MODEL}" \
        "$1" 2>/dev/null \
        | sed 's/\x1b\[[0-9;]*m//g'
}
