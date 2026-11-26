#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="/home/akhil/tts-amd"
OLLAMA_VERSION="v0.40.18"
OLLAMA_HOST_PORT="8000"

OLLAMA_DIR="$HOME/.ollama"
OLLAMA_BIN="$HOME/.local/bin/ollama"
OLLAMA_LIB_DIR="$HOME/.local/lib/ollama"
OLLAMA_LOG="/tmp/ollama-server.log"

needs_sudo() {
    [ "$(id -u)" -ne 0 ]
}

check_ollama_installed() {
    [ -x "$OLLAMA_BIN" ]
}

check_ollama_running() {
    curl -sf "http://localhost:${OLLAMA_HOST_PORT}/api/tags" >/dev/null 2>&1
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
    local model="${1:?usage: ollama.sh pull <model>}"
    if env -u HSA_OVERRIDE_GFX_VERSION -u HIP_VISIBLE_DEVICES \
        OLLAMA_HOST="localhost:${OLLAMA_HOST_PORT}" \
        "$OLLAMA_BIN" list 2>/dev/null | grep -q "$model"; then
        echo "Model ${model} already pulled"
        return 0
    fi

    echo "=== Pulling model: ${model} ==="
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
    # MoE placement for the brain: every layer on the GPU (num_gpu=99 at the
    # call sites) except the expert weights of N layers, which stay in RAM.
    # Attention and shared tensors never leave the GPU, which beats plain
    # layer splitting (num_gpu=24): 1.5 -> 1.0 s median think on the eval.
    # Dense models (Orpheus, the embedder) have no expert tensors, so this
    # does not touch them. llama-server reads LLAMA_ARG_* from the env that
    # ollama passes through. N=21 puts Qwen3-30B-A3B UD-Q3_K_XL at ~9.1 GB,
    # leaving Orpheus (2.6) and the embedder (0.8) room: 15.5 of 17.1 GB.
    # (Q4_K_M needs N=28 for the same footprint.) Ollama still predicts the
    # full model size, so Qwen must load BEFORE Orpheus or it evicts it;
    # ignis-web's warm-up does that order.
    env -u HSA_OVERRIDE_GFX_VERSION -u HIP_VISIBLE_DEVICES \
        OLLAMA_HOST="0.0.0.0:${OLLAMA_HOST_PORT}" \
        OLLAMA_KEEP_ALIVE=24h \
        LLAMA_ARG_N_CPU_MOE="${IGNIS_N_CPU_MOE:-21}" \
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
    # Anchored to the binary path: a bare "ollama serve" also matches any
    # shell whose command line merely mentions it (and kills that shell).
    if pgrep -f "^[^ ]*/ollama serve" >/dev/null 2>&1; then
        echo "Stopping Ollama..."
        pkill -f "^[^ ]*/ollama serve" 2>/dev/null || true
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

start_all() {
    start_ollama
    echo ""
    echo "=== Ollama running ==="
    echo "  Ollama (LLM):     http://localhost:${OLLAMA_HOST_PORT}"
}

stop_all() {
    stop_ollama
    echo "Ollama stopped"
}

status() {
    echo "=== Service status ==="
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
}

fix_venv_torch() {
    echo "=== Fixing PyTorch in the venv (ROCm) ==="
    "${REPO_DIR}/scripts/dbox.sh" run \
        "cd ${REPO_DIR} && \
         uv pip install --python .venv/bin/python \
         torch torchvision torchaudio \
         --index-url https://download.pytorch.org/whl/rocm7.2"
    echo "Done. Verifying..."
    "${REPO_DIR}/scripts/dbox.sh" run \
        "${REPO_DIR}/.venv/bin/python -c \
        'import torch; print(f\"torch {torch.__version__}, GPU: {torch.cuda.is_available()}\")'"
}

usage() {
    echo "Usage: $(basename "$0") <command>"
    echo ""
    echo "Setup:"
    echo "  install          Download & install Ollama with ROCm support"
    echo "  pull <model>     Pull an Ollama model"
    echo "  fix-torch        Reinstall ROCm PyTorch in the venv"
    echo ""
    echo "Services:"
    echo "  start            Start Ollama"
    echo "  stop             Stop Ollama"
    echo "  restart          Restart Ollama"
    echo "  status           Show service status"
    echo ""
    echo "Model management:"
    echo "  unload           Unload all models from VRAM (free GPU memory)"
    echo ""
    echo "Logs:"
    echo "  logs ollama      Tail Ollama log"
}

case "${1:-}" in
    install)
        install_ollama
        ;;
    pull)
        pull_model "${2:-}"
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
    stop-ollama)
        stop_ollama
        ;;
    unload)
        unload_models
        ;;
    logs)
        case "${2:-}" in
            ollama)  tail -f "$OLLAMA_LOG" ;;
            *)       echo "Usage: $(basename "$0") logs ollama" ;;
        esac
        ;;
    *)
        usage
        exit 1
        ;;
esac
