#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="/var/mnt/hdd/tts-amd"
OLLAMA_VERSION="v0.24.0"
OLLAMA_HOST_PORT="8000"
MIOTTS_PORT="8001"
GRADIO_PORT="7860"
MIOTTS_MODEL="hf.co/Aratako/MioTTS-GGUF:MioTTS-1.2B-BF16.gguf"

OLLAMA_DIR="$HOME/.ollama"
OLLAMA_BIN="$HOME/.local/bin/ollama"
OLLAMA_LIB_DIR="$HOME/.local/lib/ollama"
OLLAMA_LOG="/tmp/ollama-server.log"
MIOTTS_LOG="/tmp/miotts-server.log"
GRADIO_LOG="/tmp/gradio.log"

needs_sudo() {
    [ "$(id -u)" -ne 0 ]
}

check_ollama_installed() {
    [ -x "$OLLAMA_BIN" ]
}

check_ollama_running() {
    curl -sf "http://localhost:${OLLAMA_HOST_PORT}/api/tags" >/dev/null 2>&1
}

check_miotts_running() {
    curl -sf "http://localhost:${MIOTTS_PORT}/health" >/dev/null 2>&1
}

check_gradio_running() {
    curl -sf -o /dev/null "http://localhost:${GRADIO_PORT}/" 2>/dev/null
}

install_ollama() {
    if check_ollama_installed; then
        echo "Ollama already installed at ${OLLAMA_BIN}"
        return 0
    fi

    echo "=== Installing Ollama ${OLLAMA_VERSION} with ROCm support ==="

    local tmpdir
    tmpdir=$(mktemp -d)
    trap 'rm -rf "$tmpdir"' RETURN

    echo "Downloading Ollama ${OLLAMA_VERSION} base..."
    curl -L --progress-bar -o "${tmpdir}/ollama-base.tar.zst" \
        "https://github.com/ollama/ollama/releases/download/${OLLAMA_VERSION}/ollama-linux-amd64.tar.zst"

    echo "Downloading Ollama ${OLLAMA_VERSION} ROCm runtime..."
    curl -L --progress-bar -o "${tmpdir}/ollama-rocm.tar.zst" \
        "https://github.com/ollama/ollama/releases/download/${OLLAMA_VERSION}/ollama-linux-amd64-rocm.tar.zst"

    mkdir -p "$OLLAMA_DIR"
    mkdir -p "$HOME/.local/bin"

    echo "Extracting base..."
    tar --zstd -xf "${tmpdir}/ollama-base.tar.zst" -C "$OLLAMA_DIR"

    echo "Extracting ROCm runtime..."
    tar --zstd -xf "${tmpdir}/ollama-rocm.tar.zst" -C "$OLLAMA_DIR"

    cp "${OLLAMA_DIR}/bin/ollama" "$OLLAMA_BIN"
    chmod +x "$OLLAMA_BIN"

    link_rocm_libs

    echo "=== Ollama installed to ${OLLAMA_BIN} ==="
}

link_rocm_libs() {
    mkdir -p "$OLLAMA_LIB_DIR"
    if [ ! -L "${OLLAMA_LIB_DIR}/ollama" ] || [ ! -d "${OLLAMA_LIB_DIR}/ollama/rocm" ]; then
        ln -sfn "${OLLAMA_DIR}/lib/ollama" "${OLLAMA_LIB_DIR}/ollama"
        echo "Linked ROCm libs to ${OLLAMA_LIB_DIR}/ollama"
    fi
}

pull_model() {
    local model="${1:-$MIOTTS_MODEL}"
    if env -u HSA_OVERRIDE_GFX_VERSION -u HIP_VISIBLE_DEVICES \
        OLLAMA_HOST="localhost:${OLLAMA_HOST_PORT}" \
        "$OLLAMA_BIN" list 2>/dev/null | grep -q "$model"; then
        echo "Model ${model} already pulled"
        return 0
    fi

    echo "=== Pulling MioTTS model: ${model} ==="
    env -u HSA_OVERRIDE_GFX_VERSION -u HIP_VISIBLE_DEVICES \
        OLLAMA_HOST="localhost:${OLLAMA_HOST_PORT}" \
        "$OLLAMA_BIN" pull "$model"
    echo "=== Model pulled ==="
}

start_ollama() {
    if check_ollama_running; then
        echo "Ollama already running on port ${OLLAMA_HOST_PORT}"
        return 0
    fi

    if ! check_ollama_installed; then
        echo "Ollama not installed. Run '$(basename "$0") install' first."
        return 1
    fi

    link_rocm_libs

    echo "Starting Ollama server on port ${OLLAMA_HOST_PORT}..."
    env -u HSA_OVERRIDE_GFX_VERSION -u HIP_VISIBLE_DEVICES \
        OLLAMA_HOST="0.0.0.0:${OLLAMA_HOST_PORT}" \
        OLLAMA_KEEP_ALIVE=24h \
        nohup "$OLLAMA_BIN" serve &>"$OLLAMA_LOG" &

    local retries=15
    while [ $retries -gt 0 ]; do
        if check_ollama_running; then
            echo "Ollama server started (PID $!)"
            grep -E "inference compute" "$OLLAMA_LOG" | tail -1
            return 0
        fi
        retries=$((retries - 1))
        sleep 1
    done

    echo "ERROR: Ollama failed to start. Check ${OLLAMA_LOG}"
    return 1
}

stop_ollama() {
    if pgrep -f "ollama serve" >/dev/null 2>&1; then
        echo "Stopping Ollama..."
        pkill -f "ollama serve" 2>/dev/null || true
        sleep 1
        echo "Ollama stopped"
    else
        echo "Ollama is not running"
    fi
}

unload_models() {
    if ! check_ollama_running; then
        echo "Ollama is not running (models already unloaded)"
        return 0
    fi
    # `ollama stop` evicts from VRAM; `ollama rm` DELETES the model from
    # disk (this function used rm until 2026-07-18 — running it would
    # have thrown away ~20 GB of pulled models).
    echo "Unloading loaded models from VRAM..."
    local m unloaded=0
    while read -r m; do
        [ -n "$m" ] || continue
        env -u HSA_OVERRIDE_GFX_VERSION -u HIP_VISIBLE_DEVICES \
            OLLAMA_HOST="localhost:${OLLAMA_HOST_PORT}" \
            "$OLLAMA_BIN" stop "$m" 2>/dev/null || true
        echo "  unloaded ${m}"
        unloaded=$((unloaded + 1))
    done < <(env -u HSA_OVERRIDE_GFX_VERSION -u HIP_VISIBLE_DEVICES \
                 OLLAMA_HOST="localhost:${OLLAMA_HOST_PORT}" \
                 "$OLLAMA_BIN" ps 2>/dev/null | tail -n +2 | awk 'NF {print $1}')
    [ "$unloaded" -eq 0 ] && echo "  nothing was loaded"
    echo "Models unloaded"
}

start_miotts() {
    if check_miotts_running; then
        echo "MioTTS API already running on port ${MIOTTS_PORT}"
        return 0
    fi

    echo "Starting MioTTS API server on port ${MIOTTS_PORT}..."
    "${REPO_DIR}/scripts/dbox.sh" run \
        "cd ${REPO_DIR}/MioTTS-Inference && \
         .venv/bin/python run_server.py \
         --llm-base-url http://localhost:${OLLAMA_HOST_PORT}/v1 \
         --port ${MIOTTS_PORT}" \
        &>"$MIOTTS_LOG" &

    local retries=15
    while [ $retries -gt 0 ]; do
        if check_miotts_running; then
            echo "MioTTS API server started (PID $!)"
            return 0
        fi
        retries=$((retries - 1))
        sleep 1
    done

    echo "ERROR: MioTTS API failed to start. Check ${MIOTTS_LOG}"
    return 1
}

stop_miotts() {
    local pid
    pid=$(pgrep -f "run_server.py.*--port ${MIOTTS_PORT}" 2>/dev/null || true)
    if [ -n "$pid" ]; then
        echo "Stopping MioTTS API..."
        kill $pid 2>/dev/null || true
        sleep 1
        echo "MioTTS API stopped"
    else
        echo "MioTTS API is not running"
    fi
}

start_gradio() {
    if check_gradio_running; then
        echo "Gradio WebUI already running on port ${GRADIO_PORT}"
        return 0
    fi

    echo "Starting Gradio WebUI on port ${GRADIO_PORT}..."
    MIOTTS_API_BASE="http://localhost:${MIOTTS_PORT}" \
        "${REPO_DIR}/scripts/dbox.sh" run \
        "cd ${REPO_DIR}/MioTTS-Inference && \
         MIOTTS_API_BASE=http://localhost:${MIOTTS_PORT} \
         .venv/bin/python run_gradio.py --server-name 0.0.0.0" \
        &>"$GRADIO_LOG" &

    local retries=15
    while [ $retries -gt 0 ]; do
        if check_gradio_running; then
            echo "Gradio WebUI started (PID $!)"
            return 0
        fi
        retries=$((retries - 1))
        sleep 1
    done

    echo "ERROR: Gradio failed to start. Check ${GRADIO_LOG}"
    return 1
}

stop_gradio() {
    local pid
    pid=$(pgrep -f "run_gradio.py" 2>/dev/null || true)
    if [ -n "$pid" ]; then
        echo "Stopping Gradio WebUI..."
        kill $pid 2>/dev/null || true
        sleep 1
        echo "Gradio WebUI stopped"
    else
        echo "Gradio WebUI is not running"
    fi
}

start_all() {
    start_ollama
    pull_model
    start_miotts
    start_gradio
    echo ""
    echo "=== All services running ==="
    echo "  Ollama (LLM):     http://localhost:${OLLAMA_HOST_PORT}"
    echo "  MioTTS API:       http://localhost:${MIOTTS_PORT}"
    echo "  Gradio WebUI:     http://localhost:${GRADIO_PORT}"
}

stop_all() {
    stop_gradio
    stop_miotts
    stop_ollama
    echo "All services stopped"
}

status() {
    echo "=== TTS Services Status ==="
    if check_ollama_running; then
        echo "  Ollama (LLM):     RUNNING on port ${OLLAMA_HOST_PORT}"
        local gpu_info
        gpu_info=$(grep "inference compute" "$OLLAMA_LOG" 2>/dev/null | grep -v "cpu" | tail -1 || echo "")
        if [ -n "$gpu_info" ]; then
            echo "    ${gpu_info##*msg=}"
        fi
    else
        echo "  Ollama (LLM):     STOPPED"
    fi

    if check_miotts_running; then
        echo "  MioTTS API:       RUNNING on port ${MIOTTS_PORT}"
    else
        echo "  MioTTS API:       STOPPED"
    fi

    if check_gradio_running; then
        echo "  Gradio WebUI:     RUNNING on port ${GRADIO_PORT}"
    else
        echo "  Gradio WebUI:     STOPPED"
    fi
}

fix_venv_torch() {
    echo "=== Fixing PyTorch in MioTTS venv (ROCm) ==="
    "${REPO_DIR}/scripts/dbox.sh" run \
        "cd ${REPO_DIR}/MioTTS-Inference && \
         uv pip install --python .venv/bin/python \
         torch torchvision torchaudio \
         --index-url https://download.pytorch.org/whl/rocm7.2"
    echo "Done. Verifying..."
    "${REPO_DIR}/scripts/dbox.sh" run \
        "${REPO_DIR}/MioTTS-Inference/.venv/bin/python -c \
        'import torch; print(f\"torch {torch.__version__}, GPU: {torch.cuda.is_available()}\")'"
}

usage() {
    echo "Usage: $(basename "$0") <command>"
    echo ""
    echo "Setup:"
    echo "  install          Download & install Ollama with ROCm support"
    echo "  pull [model]     Pull MioTTS model (default: ${MIOTTS_MODEL})"
    echo "  fix-torch        Reinstall ROCm PyTorch in MioTTS venv"
    echo ""
    echo "Services:"
    echo "  start            Start all services (ollama + miotts + gradio)"
    echo "  stop             Stop all services"
    echo "  restart          Stop and start all services"
    echo "  status           Show status of all services"
    echo ""
    echo "Individual services:"
    echo "  start-ollama     Start only Ollama"
    echo "  start-miotts     Start only MioTTS API"
    echo "  start-gradio     Start only Gradio WebUI"
    echo "  stop-ollama      Stop only Ollama"
    echo "  stop-miotts      Stop only MioTTS API"
    echo "  stop-gradio      Stop only Gradio WebUI"
    echo ""
    echo "Model management:"
    echo "  unload           Unload all models from VRAM (free GPU memory)"
    echo ""
    echo "Logs:"
    echo "  logs ollama      Tail Ollama log"
    echo "  logs miotts      Tail MioTTS log"
    echo "  logs gradio      Tail Gradio log"
}

case "${1:-}" in
    install)
        install_ollama
        ;;
    pull)
        pull_model "${2:-$MIOTTS_MODEL}"
        ;;
    fix-torch)
        fix_venv_torch
        ;;
    start)
        start_all
        ;;
    stop)
        stop_all
        ;;
    restart)
        stop_all
        echo ""
        start_all
        ;;
    status)
        status
        ;;
    start-ollama)
        start_ollama
        ;;
    start-miotts)
        start_miotts
        ;;
    start-gradio)
        start_gradio
        ;;
    stop-ollama)
        stop_ollama
        ;;
    stop-miotts)
        stop_miotts
        ;;
    stop-gradio)
        stop_gradio
        ;;
    unload)
        unload_models
        ;;
    logs)
        case "${2:-}" in
            ollama)  tail -f "$OLLAMA_LOG" ;;
            miotts)  tail -f "$MIOTTS_LOG" ;;
            gradio)  tail -f "$GRADIO_LOG" ;;
            *)       echo "Usage: $(basename "$0") logs {ollama|miotts|gradio}" ;;
        esac
        ;;
    *)
        usage
        exit 1
        ;;
esac
