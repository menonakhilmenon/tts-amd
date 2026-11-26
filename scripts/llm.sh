# Shared one-shot LLM helpers. Source this file, then call:
#   llm_run_local "<prompt>"  — the resident Qwen via ollama. Everything uses this.
#   llm_run "<prompt>"        — cloud GLM via the opencode server. Only the nightly
#                               dream (ignis_memory.py) uses it.
# Config via env: OPENCODE_PORT (default 4096), LLM_MODEL (default zai-coding-plan/glm-5.1)

OPENCODE_PORT="${OPENCODE_PORT:-4096}"
OPENCODE_URL="http://localhost:${OPENCODE_PORT}"
LLM_MODEL="${LLM_MODEL:-zai-coding-plan/glm-5.1}"
OPENCODE_LOG="${OPENCODE_LOG:-/home/akhil/tts-amd/.opencode-serve.log}"

ensure_opencode() {
    if curl -sf "${OPENCODE_URL}/global/health" >/dev/null 2>&1; then
        return 0
    fi
    # Supervised path: if the systemd unit is installed (scripts/
    # install-opencode-service.sh), start it and let systemd own the
    # process — never race it with a nohup'd twin on the same port.
    if systemctl --user cat opencode-server.service >/dev/null 2>&1; then
        echo "Starting opencode-server.service..." >&2
        systemctl --user start opencode-server.service 2>/dev/null || true
        for _ in $(seq 1 30); do
            if curl -sf "${OPENCODE_URL}/global/health" >/dev/null 2>&1; then
                sleep 0.5
                return 0
            fi
            sleep 1
        done
        echo "ERROR: opencode-server.service failed to become healthy" >&2
        return 1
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
# Default is the "smart" local model (Qwen3-30B-A3B). num_gpu/num_ctx MUST
# match ignis-ctl.py's SMART settings — a mismatch makes ollama reload the
# 19GB model on every call and can evict the TTS model from the 16GB card.
OLLAMA_URL="${OLLAMA_URL:-http://localhost:8000}"
LOCAL_LLM_MODEL="${LOCAL_LLM_MODEL:-hf.co/unsloth/Qwen3-30B-A3B-Instruct-2507-GGUF:UD-Q3_K_XL}"
LOCAL_LLM_NUM_GPU="${LOCAL_LLM_NUM_GPU:-99}"

# llm_run_local <prompt> [temperature] [max-time] — the resident Qwen
# via ollama. Factual/JSON callers should pass a low temperature (the
# 0.6 default suits prose) and a max-time that covers prompt-processing
# on long inputs.
llm_run_local() {
    curl -sf --max-time "${3:-60}" "${OLLAMA_URL}/api/chat" -d "$(jq -n \
        --arg model "$LOCAL_LLM_MODEL" --arg prompt "$1" \
        --argjson temp "${2:-0.6}" \
        --argjson ngpu "$LOCAL_LLM_NUM_GPU" \
        '{model: $model, stream: false, think: false,
          options: {temperature: $temp, num_ctx: 8192, num_gpu: $ngpu},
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
