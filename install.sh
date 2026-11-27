#!/usr/bin/env bash
#
# install.sh — one-shot installer for the Ignis voice stack.
#
# Takes a fresh clone to a working install: rewrites the baked-in repo path,
# builds the GPU container, creates the Python environment, installs Ollama and
# the models, and registers every host integration in dependency order.
#
# Every stage is idempotent — re-running is the supported way to repair a
# partial install. Nothing is uninstalled or overwritten without saying so.
#
#   ./install.sh                       # full install, prompts before host changes
#   ./install.sh --dry-run             # print the plan, touch nothing
#   ./install.sh --yes                 # non-interactive
#   ./install.sh --list-stages
#   ./install.sh --stage services      # just one stage
#   ./install.sh --from ollama         # resume from a stage onward
#   ./install.sh --skip rocm --skip validate
#
set -euo pipefail

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# The path this repo was authored against. Every script in the tree carries it
# as a literal; the `relocate` stage rewrites it to wherever you cloned.
SENTINEL_PATH="/home/akhil/tts-amd"

# Where this script actually lives — the real repo root.
REPO_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"

CONTAINER_NAME="tts-amd"
VENV_DIR="${REPO_DIR}/.venv"
VENV_PY="${VENV_DIR}/bin/python"

# Ollama models the stack cannot run without.
OLLAMA_PORT=8000
SMART_MODEL="hf.co/unsloth/Qwen3-30B-A3B-Instruct-2507-GGUF:UD-Q3_K_XL"
EMBED_MODEL="qwen3-embedding:0.6b"
VOICE_MODEL_NAME="ignis-orpheus"

STAGES=(preflight relocate container rocm venv ollama pocket opencode services validate qtts)

DRY_RUN=0
ASSUME_YES=0
ONLY_STAGE=""
FROM_STAGE=""
SKIP_STAGES=()

# ---------------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------------

if [ -t 1 ]; then
    C_RESET=$'\033[0m'; C_BOLD=$'\033[1m'; C_DIM=$'\033[2m'
    C_RED=$'\033[31m'; C_GREEN=$'\033[32m'; C_YELLOW=$'\033[33m'; C_BLUE=$'\033[34m'
else
    C_RESET=""; C_BOLD=""; C_DIM=""; C_RED=""; C_GREEN=""; C_YELLOW=""; C_BLUE=""
fi

WARNINGS=()

say()  { printf '%s\n' "$*"; }
step() { printf '\n%s==> %s%s\n' "${C_BOLD}${C_BLUE}" "$*" "${C_RESET}"; }
ok()   { printf '  %s✓%s %s\n' "${C_GREEN}" "${C_RESET}" "$*"; }
info() { printf '  %s·%s %s\n' "${C_DIM}" "${C_RESET}" "$*"; }
warn() { printf '  %s!%s %s\n' "${C_YELLOW}" "${C_RESET}" "$*"; WARNINGS+=("$*"); }
die()  { printf '\n%serror:%s %s\n' "${C_RED}${C_BOLD}" "${C_RESET}" "$*" >&2; exit 1; }

# Echo a command in dry-run, execute it otherwise.
run() {
    if [ "$DRY_RUN" -eq 1 ]; then
        printf '  %s$ %s%s\n' "${C_DIM}" "$*" "${C_RESET}"
    else
        "$@"
    fi
}

# Report a completed action — suppressed in dry-run, where nothing was done.
did() { [ "$DRY_RUN" -eq 1 ] || ok "$*"; }

confirm() {
    [ "$ASSUME_YES" -eq 1 ] && return 0
    [ "$DRY_RUN" -eq 1 ] && return 0
    local reply
    printf '  %s?%s %s [y/N] ' "${C_YELLOW}" "${C_RESET}" "$1"
    read -r reply </dev/tty || reply=""
    [[ "$reply" =~ ^[Yy] ]]
}

have() { command -v "$1" >/dev/null 2>&1; }

# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------

usage() {
    sed -n '3,18p' "$0" | sed 's/^# \{0,1\}//'
    printf '\nStages, in order:\n'
    printf '  %s\n' "${STAGES[@]}"
    printf '\nOptions:\n'
    cat <<'EOF'
  --dry-run          Print every action without performing it
  --yes, -y          Never prompt
  --stage <name>     Run exactly one stage
  --from <name>      Start at this stage and run the rest
  --skip <name>      Skip a stage (repeatable)
  --list-stages      Print the stage list and exit
  --help, -h         This message
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --dry-run)     DRY_RUN=1 ;;
        --yes|-y)      ASSUME_YES=1 ;;
        --stage)       ONLY_STAGE="${2:?--stage needs a name}"; shift ;;
        --from)        FROM_STAGE="${2:?--from needs a name}"; shift ;;
        --skip)        SKIP_STAGES+=("${2:?--skip needs a name}"); shift ;;
        --list-stages) printf '%s\n' "${STAGES[@]}"; exit 0 ;;
        --help|-h)     usage; exit 0 ;;
        *)             die "unknown option: $1 (try --help)" ;;
    esac
    shift
done

stage_exists() {
    local s
    for s in "${STAGES[@]}"; do [ "$s" = "$1" ] && return 0; done
    return 1
}

[ -n "$ONLY_STAGE" ] && ! stage_exists "$ONLY_STAGE" && die "no such stage: $ONLY_STAGE"
[ -n "$FROM_STAGE" ] && ! stage_exists "$FROM_STAGE" && die "no such stage: $FROM_STAGE"
for s in ${SKIP_STAGES+"${SKIP_STAGES[@]}"}; do
    stage_exists "$s" || die "no such stage: $s"
done

should_run() {
    local name="$1" s
    if [ -n "$ONLY_STAGE" ]; then [ "$name" = "$ONLY_STAGE" ]; return; fi
    for s in ${SKIP_STAGES+"${SKIP_STAGES[@]}"}; do
        [ "$s" = "$name" ] && return 1
    done
    return 0
}

# ---------------------------------------------------------------------------
# Stage: preflight
# ---------------------------------------------------------------------------

# Host commands the stack genuinely cannot work without.
REQUIRED_HOST_CMDS=(git curl jq flock setsid python3 systemctl)
# Needed for the container and the GPU runtime.
CONTAINER_CMDS=(podman distrobox)
# Audio. pw-record/wpctl come from pipewire-utils, the rest from pulseaudio-utils.
AUDIO_CMDS=(pactl paplay parecord pw-record wpctl)
# Everything below degrades gracefully, but something visible stops working.
OPTIONAL_CMDS=(claude opencode wl-copy notify-send kbuildsycoca6 kdeconnect-cli bc)

pkg_hint() {
    # Best-effort mapping from a missing command to an install hint.
    case "$1" in
        pw-record|wpctl)            echo "pipewire-utils / wireplumber" ;;
        pactl|paplay|parecord)      echo "pulseaudio-utils" ;;
        wl-copy)                    echo "wl-clipboard" ;;
        notify-send)                echo "libnotify" ;;
        kbuildsycoca6)              echo "kf6-kservice (KDE only)" ;;
        kdeconnect-cli)             echo "kdeconnect (optional)" ;;
        claude)                     echo "Claude Code — https://claude.com/claude-code" ;;
        opencode)                   echo "opencode — https://opencode.ai" ;;
        distrobox|podman)           echo "$1" ;;
        *)                          echo "$1" ;;
    esac
}

stage_preflight() {
    step "Preflight"

    info "repo root: ${REPO_DIR}"

    [ -f "${REPO_DIR}/orpheus/speak.py" ] || die "this does not look like the tts-amd repo (orpheus/speak.py missing)"

    if [ "$(id -u)" -eq 0 ]; then
        die "do not run this as root — it installs into your user's \$HOME and systemd user session"
    fi

    # --- required ---
    local missing=()
    local c
    for c in "${REQUIRED_HOST_CMDS[@]}" "${CONTAINER_CMDS[@]}" "${AUDIO_CMDS[@]}"; do
        have "$c" || missing+=("$c")
    done
    if [ "${#missing[@]}" -gt 0 ]; then
        say ""
        for c in "${missing[@]}"; do
            printf '  %s✗%s %-14s install: %s\n' "${C_RED}" "${C_RESET}" "$c" "$(pkg_hint "$c")"
        done
        die "${#missing[@]} required command(s) missing — install them and re-run"
    fi
    ok "required host commands present"

    # --- optional ---
    local soft=()
    for c in "${OPTIONAL_CMDS[@]}"; do
        have "$c" || soft+=("$c")
    done
    if [ "${#soft[@]}" -gt 0 ]; then
        for c in "${soft[@]}"; do
            warn "$c not found — $(pkg_hint "$c")"
        done
    else
        ok "optional host commands present"
    fi

    # --- GPU ---
    if [ -e /dev/kfd ] && [ -e /dev/dri ]; then
        ok "AMD compute devices present (/dev/kfd, /dev/dri)"
        if [ ! -r /dev/kfd ]; then
            warn "/dev/kfd is not readable by you — add yourself to the 'render' and 'video' groups, then re-login"
        fi
    else
        warn "/dev/kfd or /dev/dri missing — the container will have no GPU. ROCm and all inference will fail."
    fi

    # --- desktop session ---
    if [ "${XDG_CURRENT_DESKTOP:-}" != "KDE" ]; then
        warn "desktop is '${XDG_CURRENT_DESKTOP:-unknown}', not KDE — the global hotkeys use the KDE-only X-KDE-Shortcuts key and will NOT be registered. See docs/reference.md § Hotkeys do nothing."
    fi
    if [ -z "${WAYLAND_DISPLAY:-}" ]; then
        warn "not a Wayland session — 'listen --copy' uses wl-copy and will not work"
    fi

    # --- filesystem ---
    # findmnt is the reliable answer; stat's %T does not name ntfs3, so fall
    # back to its raw magic (0x7366746e).
    local fstype
    fstype="$(findmnt -no FSTYPE --target "$REPO_DIR" 2>/dev/null | tail -1)"
    if [ -z "$fstype" ]; then
        case "$(stat -f -c %t "$REPO_DIR" 2>/dev/null)" in
            7366746e) fstype="ntfs3" ;;
            5346544e) fstype="ntfs"  ;;
            *)        fstype="$(stat -f -c %T "$REPO_DIR" 2>/dev/null || echo unknown)" ;;
        esac
    fi
    info "filesystem at repo root: ${fstype}"
    if [ "$fstype" = "ntfs3" ] || [ "$fstype" = "ntfs" ]; then
        warn "the repo is on ntfs3, whose truncate path can wedge inodes in unkillable D-state under concurrency. Everything in this repo appends and renames rather than truncating; keep it that way."
    fi

    # --- ports ---
    local p
    for p in 8000 4096; do
        if (exec 3<>"/dev/tcp/127.0.0.1/${p}") 2>/dev/null; then
            exec 3<&- 3>&-
            info "port ${p} already has a listener (fine if this is an existing install)"
        fi
    done

    # --- disk space ---
    local avail_gb
    avail_gb="$(df -BG --output=avail "$REPO_DIR" 2>/dev/null | tail -1 | tr -dc '0-9' || echo 0)"
    if [ "${avail_gb:-0}" -lt 60 ]; then
        warn "only ${avail_gb}G free at the repo. The models alone need roughly 45G (Qwen3-30B ~18G, the voice GGUFs ~9G, ROCm and the container ~15G)."
    else
        ok "${avail_gb}G free"
    fi
}

# ---------------------------------------------------------------------------
# Stage: relocate
# ---------------------------------------------------------------------------

# The path currently baked into the tree, read back from a known file so that
# relocating twice (clone -> A -> B) works.
current_baked_path() {
    local probe="${REPO_DIR}/speak"
    [ -f "$probe" ] || { echo "$SENTINEL_PATH"; return; }
    sed -n 's/^REPO_DIR="\(.*\)"$/\1/p' "$probe" | head -1
}

stage_relocate() {
    step "Repo path"

    local from
    from="$(current_baked_path)"
    [ -n "$from" ] || from="$SENTINEL_PATH"

    if [ "$from" = "$REPO_DIR" ]; then
        ok "scripts already point at ${REPO_DIR}"
        return 0
    fi

    say ""
    info "the tree is written for : ${from}"
    info "it is actually cloned to: ${REPO_DIR}"
    say ""
    say "  Every script, systemd unit template, the Ollama Modelfile and the"
    say "  distrobox definition carry this path as a literal. They must be"
    say "  rewritten before anything will run."
    say ""

    # Tracked text files only — never touch .git, worktrees, models or venvs.
    local files=()
    local f
    while IFS= read -r -d '' f; do
        [ -f "${REPO_DIR}/${f}" ] || continue
        grep -Iq . "${REPO_DIR}/${f}" 2>/dev/null || continue   # skip binaries
        grep -qF "$from" "${REPO_DIR}/${f}" 2>/dev/null && files+=("$f")
    done < <(git -C "$REPO_DIR" ls-files -z 2>/dev/null || printf '')

    if [ "${#files[@]}" -eq 0 ]; then
        warn "no tracked file contains ${from} — nothing to rewrite"
        return 0
    fi

    info "${#files[@]} tracked files contain the old path"
    if [ "$DRY_RUN" -eq 1 ]; then
        printf '  %s%s%s\n' "${C_DIM}" "${files[*]}" "${C_RESET}"
        return 0
    fi

    confirm "Rewrite ${from} -> ${REPO_DIR} in ${#files[@]} files?" \
        || die "cannot continue without relocating; re-run with --skip relocate only if you have done this yourself"

    # sed -i writes a temp file and renames, which is also the ntfs3-safe pattern.
    ( cd "$REPO_DIR" && printf '%s\0' "${files[@]}" | xargs -0 sed -i "s|${from}|${REPO_DIR}|g" )
    ok "rewrote ${#files[@]} files"

    local left
    left="$(grep -rIl --exclude-dir=.git --exclude-dir=.claude -F "$from" "$REPO_DIR" 2>/dev/null | wc -l)"
    if [ "$left" -gt 0 ]; then
        warn "${left} untracked file(s) still mention ${from} — generated state, usually safe to ignore"
    fi

    warn "the rewrite shows up as a large 'git diff'. That is expected: commit it on your fork, or run 'git stash' before pulling upstream changes."
}

# ---------------------------------------------------------------------------
# Stage: container
# ---------------------------------------------------------------------------

stage_container() {
    step "GPU container"

    if distrobox list 2>/dev/null | grep -q "$CONTAINER_NAME"; then
        ok "container '${CONTAINER_NAME}' exists"
        if ! distrobox list 2>/dev/null | grep "$CONTAINER_NAME" | grep -q Up; then
            run podman start "$CONTAINER_NAME"
        fi

        # A container whose apt is broken cannot stay up: its init hook runs
        # apt-get, distrobox tears the container down when an init hook fails,
        # and you can then never get a shell inside long enough to repair it.
        # init-container.sh self-heals on start, so surface it rather than
        # letting every later stage die mysteriously.
        if [ "$DRY_RUN" -eq 0 ]; then
            if ! podman exec -u root "$CONTAINER_NAME" apt-get check >/dev/null 2>&1; then
                warn "apt inside the container is in a broken state. Restarting it so the init hook can repair itself."
                podman stop "$CONTAINER_NAME" >/dev/null 2>&1 || true
                podman start "$CONTAINER_NAME" >/dev/null 2>&1 || true
                sleep 10
                if podman exec -u root "$CONTAINER_NAME" apt-get check >/dev/null 2>&1; then
                    ok "container apt repaired"
                else
                    die "the container's package database is still broken; see docs/reference.md § The container exits immediately"
                fi
            fi
        fi
        return 0
    fi

    info "creating ubuntu:22.04 container with /dev/kfd + /dev/dri, repo bind-mounted"
    info "its init hook installs the apt base layer — this takes a few minutes"
    run "${REPO_DIR}/scripts/dbox.sh" create
    did "container created"
}

in_container() {
    if [ "$DRY_RUN" -eq 1 ]; then
        printf '  %s$ dbox.sh run %s%s\n' "${C_DIM}" "$1" "${C_RESET}"
    else
        "${REPO_DIR}/scripts/dbox.sh" run "$1"
    fi
}

# ---------------------------------------------------------------------------
# Stage: rocm
# ---------------------------------------------------------------------------

stage_rocm() {
    step "ROCm"

    if [ "$DRY_RUN" -eq 0 ] && "${REPO_DIR}/scripts/dbox.sh" run "test -d /opt/rocm/lib" >/dev/null 2>&1; then
        ok "ROCm already installed in the container"
        return 0
    fi

    info "installing ROCm and ROCm PyTorch inside the container (large download, ~20-40 min)"
    in_container "sudo bash ${REPO_DIR}/scripts/install-rocm.sh"
    did "ROCm installed"
}

# ---------------------------------------------------------------------------
# Stage: venv
# ---------------------------------------------------------------------------

stage_venv() {
    step "Python environment"

    local req="${REPO_DIR}/requirements/runtime.txt"
    [ -f "$req" ] || die "missing ${req}"

    if [ ! -x "$VENV_PY" ]; then
        # Pin the interpreter rather than inheriting the base image's. The
        # container is Ubuntu 22.04 (python3 = 3.10); this stack is developed
        # and tested on 3.12, and uv can fetch that itself, so the venv does not
        # depend on which Ubuntu the container happens to be built from.
        if ! in_container "command -v uv >/dev/null" >/dev/null 2>&1; then
            info "installing uv into the container (needed for a Python 3.12 venv)"
            in_container "curl -LsSf https://astral.sh/uv/install.sh | sh"
        fi
        info "creating the Python 3.12 venv at .venv"
        in_container "export PATH=\"\$HOME/.local/bin:\$PATH\"; cd ${REPO_DIR} && uv venv --python 3.12"
    else
        ok "venv exists"
        if [ "$DRY_RUN" -eq 0 ]; then
            local pyver
            pyver="$("$VENV_PY" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null || echo "?")"
            case "$pyver" in
                3.1[2-9]|3.[2-9]*) info "venv Python ${pyver}" ;;
                *) warn "the venv is Python ${pyver}; this stack is tested on 3.12. Delete .venv and re-run this stage to rebuild it." ;;
            esac
        fi
    fi

    info "installing runtime dependencies"
    in_container "${VENV_PY} -m pip install --upgrade pip -q"
    in_container "${VENV_PY} -m pip install -r ${req}"

    # snac depends on torch, and pip resolves that to the CUDA build from PyPI.
    # ollama.sh fix-torch swaps in the ROCm wheels. Run it unconditionally — it
    # is a no-op when torch is already the ROCm build.
    info "ensuring PyTorch is the ROCm build, not CUDA"
    run "${REPO_DIR}/scripts/ollama.sh" fix-torch

    # The voiceprint gate's model (public, ~80 MB). Without it ignis-web
    # still runs; every voice passes the gate.
    if [ "$DRY_RUN" -eq 0 ]; then
        if "$VENV_PY" -c "import huggingface_hub as h; h.snapshot_download('speechbrain/spkrec-ecapa-voxceleb')" >/dev/null 2>&1; then
            ok "voiceprint model (speechbrain/spkrec-ecapa-voxceleb) cached"
        else
            warn "could not fetch speechbrain/spkrec-ecapa-voxceleb: the voiceprint gate will pass every voice"
        fi
    fi

    if [ "$DRY_RUN" -eq 0 ]; then
        if in_container "${VENV_PY} -c 'import torch; print(torch.__version__); print(torch.cuda.is_available())'" 2>/dev/null | tail -1 | grep -qi true; then
            ok "PyTorch sees the GPU"
        else
            # A missing /opt/rocm in the container makes the ROCm torch wheels
            # die in the dynamic loader with a bare "(null): No such file or
            # directory" and no traceback — worth naming, because the message
            # gives no clue on its own.
            if ! in_container "test -d /opt/rocm/lib" >/dev/null 2>&1; then
                warn "ROCm is NOT installed in the container (/opt/rocm is missing), so the ROCm torch wheels cannot load. Symptom: 'import torch' dies with '(null): No such file or directory' and no traceback, and the SNAC and STT daemons never start. Fix: ./install.sh --stage rocm"
            else
                warn "PyTorch cannot see the GPU. SNAC decoding will fall back to CPU and speech will be slow. Check 'dbox.sh run rocminfo'."
            fi
        fi
    fi
}

# ---------------------------------------------------------------------------
# Stage: qtts (opt-in: runs only as `--stage qtts`)
# ---------------------------------------------------------------------------

# The Qwen3-TTS voice (orpheus/qtts.py, IGNIS_TTS_ENGINE=qwen3tts) needs a
# newer transformers than .venv's, so its packages go into a --target overlay
# that qtts.py puts first on sys.path. --no-deps throughout: torch, numpy,
# soundfile etc. come from .venv, and torch must never be re-resolved (it
# would come back as the CUDA build). The fine-tuned model and the reference
# clip are local artefacts (orpheus/qtts_finetune/README.md), not downloads.
QTTS_PKGS=(qwen-tts==0.1.1 transformers==4.57.3 accelerate==1.12.0 einops==0.8.2
           librosa==1.0.1 audioread==3.1.0 decorator==5.3.2 lazy_loader==0.6
           msgpack==1.2.4 platformdirs==4.14.8 pooch==1.9.0 sox==1.5.0
           soxr==1.1.0 threadpoolctl==3.8.0)

stage_qtts() {
    step "Qwen3-TTS voice (opt-in)"
    if [ "$ONLY_STAGE" != qtts ]; then
        info "skipped: opt-in, run ./install.sh --stage qtts"
        return 0
    fi
    run "$VENV_PY" -m pip install -q --no-deps --upgrade \
        --target "${REPO_DIR}/orpheus/qtts-pydeps" "${QTTS_PKGS[@]}"
    if [ "$DRY_RUN" -eq 0 ]; then
        if env -u HSA_OVERRIDE_GFX_VERSION "$VENV_PY" -c "import sys; sys.path.insert(0, '${REPO_DIR}/orpheus/qtts-pydeps'); import qwen_tts, torch; assert 'rocm' in torch.__version__ or torch.version.hip" 2>/dev/null; then
            ok "qwen_tts imports over .venv's ROCm torch"
        else
            warn "qwen_tts does not import; run: .venv/bin/python orpheus/qtts.py say test -o /dev/shm/t.wav"
        fi
        [ -f "${REPO_DIR}/orpheus/ignis-qtts/config.json" ] \
            && ok "fine-tuned voice at orpheus/ignis-qtts" \
            || warn "no orpheus/ignis-qtts: qtts.py falls back to cloning orpheus/qtts-ref.wav with the Base model"
    fi
}

# ---------------------------------------------------------------------------
# Stage: pocket (opt-in: runs only as `--stage pocket`)
# ---------------------------------------------------------------------------

# The Pocket TTS voice (orpheus/pocket.py), Ignis's default voice (CPU only),
# in its own --target overlay for the same reason as qtts. Its other deps
# (einops, safetensors, sentencepiece, tokenizers, scipy...) are already in
# .venv. The weights are gated on Hugging Face (kyutai/pocket-tts): accept
# the terms once (and `hf auth login`); they download on first start. The
# reference orpheus/pocket-ref.wav is game audio, so not in git: the first
# start builds it from the clips named in orpheus/pocket-ref.clips (in
# orpheus/training_data_v11), else the voice falls back to a stock one.
POCKET_PKGS=(pocket-tts==4.0.1 typer==0.29.3)

stage_pocket() {
    step "Pocket TTS voice (the default voice)"
    run "$VENV_PY" -m pip install -q --no-deps --upgrade \
        --target "${REPO_DIR}/orpheus/pocket-pydeps" "${POCKET_PKGS[@]}"
    if [ "$DRY_RUN" -eq 0 ]; then
        if "$VENV_PY" -c "import sys; sys.path.insert(0, '${REPO_DIR}/orpheus/pocket-pydeps'); import pocket_tts" 2>/dev/null; then
            ok "pocket_tts imports over .venv"
        else
            warn "pocket_tts does not import; run: .venv/bin/python orpheus/pocket.py say test -o /dev/shm/t.wav"
        fi
        if [ -f "${REPO_DIR}/orpheus/pocket-ref.wav" ]; then
            ok "reference clip at orpheus/pocket-ref.wav"
        elif "$VENV_PY" -c "import sys; sys.argv=['x']; sys.path.insert(0, '${REPO_DIR}/orpheus'); import pocket; sys.exit(0 if pocket.build_reference() else 1)" 2>/dev/null; then
            ok "built orpheus/pocket-ref.wav from orpheus/pocket-ref.clips"
        else
            warn "no orpheus/pocket-ref.wav and its clips are missing: Ignis will speak with a stock voice (see orpheus/pocket.py)"
        fi
        if "$VENV_PY" -c "import huggingface_hub as h; h.hf_hub_download('kyutai/pocket-tts', 'README.md')" >/dev/null 2>&1; then
            ok "Hugging Face access to kyutai/pocket-tts"
        else
            warn "cannot download kyutai/pocket-tts: accept its terms at huggingface.co/kyutai/pocket-tts and run 'hf auth login'"
        fi
    fi
}

# ---------------------------------------------------------------------------
# Stage: ollama
# ---------------------------------------------------------------------------

ollama_cli() {
    OLLAMA_HOST="localhost:${OLLAMA_PORT}" \
        env -u HSA_OVERRIDE_GFX_VERSION -u HIP_VISIBLE_DEVICES \
        "${HOME}/.local/bin/ollama" "$@"
}

stage_ollama() {
    step "Ollama and models"

    if [ -x "${HOME}/.local/bin/ollama" ]; then
        ok "ollama binary present"
    else
        info "installing Ollama with the ROCm runtime into ~/.local"
        run "${REPO_DIR}/scripts/ollama.sh" install
    fi

    if ! curl -sf "http://localhost:${OLLAMA_PORT}/api/tags" >/dev/null 2>&1; then
        info "starting Ollama on port ${OLLAMA_PORT}"
        run "${REPO_DIR}/scripts/ollama.sh" start-ollama
    fi
    ok "Ollama answering on ${OLLAMA_PORT}"

    if [ "$DRY_RUN" -eq 1 ]; then
        info "would pull: ${EMBED_MODEL}, ${SMART_MODEL}"
        info "would create: ${VOICE_MODEL_NAME} from orpheus/Modelfile.ignis"
        return 0
    fi

    local have_models m
    have_models="$(ollama_cli list 2>/dev/null || true)"

    for m in "$EMBED_MODEL" "$SMART_MODEL"; do
        if printf '%s' "$have_models" | grep -qF "$m"; then
            ok "${m} present"
        else
            info "pulling ${m}"
            ollama_cli pull "$m"
        fi
    done

    # --- the voice itself ---
    local gguf
    gguf="$(sed -n 's/^FROM \(.*\)$/\1/p' "${REPO_DIR}/orpheus/Modelfile.ignis" | head -1)"
    if printf '%s' "$have_models" | grep -qE "^${VOICE_MODEL_NAME}\b"; then
        ok "${VOICE_MODEL_NAME} present"
    elif [ -n "$gguf" ] && [ -f "$gguf" ]; then
        info "creating ${VOICE_MODEL_NAME} from $(basename "$gguf")"
        ( cd "${REPO_DIR}/orpheus" && ollama_cli create "$VOICE_MODEL_NAME" -f Modelfile.ignis )
        ok "${VOICE_MODEL_NAME} created"
    else
        warn "the fine-tuned voice weights are NOT in this repo — *.gguf is gitignored and they are ~2GB. Without ${gguf:-orpheus/*.gguf} there is no Ignis voice. Restore it from a backup, or retrain: see orpheus/README.md."
    fi
}

# ---------------------------------------------------------------------------
# Stage: opencode config
# ---------------------------------------------------------------------------

stage_opencode() {
    step "OpenCode configuration"

    local cfg="${HOME}/.config/opencode/opencode.jsonc"

    if [ -f "$cfg" ] && grep -q '"oneshot"' "$cfg" 2>/dev/null; then
        ok "tool-less 'oneshot' agent already defined"
    elif [ -f "$cfg" ]; then
        warn "${cfg} exists but defines no 'oneshot' agent. Every internal LLM call runs 'opencode run --agent oneshot'; without a tool-less agent the default one has bash and has been observed running ./speak itself, server-side. Add:"
        say ""
        say '      "agent": { "oneshot": { "description": "Tool-less one-shot answers for the voice pipeline", "tools": { "*": false } } }'
        say ""
    else
        info "writing ${cfg} with the tool-less 'oneshot' agent"
        run mkdir -p "$(dirname "$cfg")"
        if [ "$DRY_RUN" -eq 0 ]; then
            cat > "${cfg}.tmp" <<'EOF'
{
  // Tool-less agent used by every internal LLM call in the voice pipeline
  // (scripts/llm.sh runs `opencode run --agent oneshot`). Without it the
  // default agent has bash available and will occasionally act on a prompt
  // instead of answering it.
  "agent": {
    "oneshot": {
      "description": "Tool-less one-shot answers for the voice pipeline",
      "mode": "primary",
      "tools": { "*": false }
    }
  }
}
EOF
            mv "${cfg}.tmp" "$cfg"
        fi
        did "wrote ${cfg}"
    fi

    if [ "$DRY_RUN" -eq 0 ] && ! opencode auth list >/dev/null 2>&1; then
        warn "opencode does not appear to be authenticated. The nightly dream's cloud model (IGNIS_DREAM_MODEL) will fail and fall back to the local model. Run 'opencode auth login'."
    fi

    warn "if you keep an API key in ${cfg}, use \"{env:YOUR_VAR}\" rather than the literal key — this file is on the backup list and travels with it."
}

# ---------------------------------------------------------------------------
# Stage: host services
# ---------------------------------------------------------------------------

stage_services() {
    step "Host integrations"

    say ""
    say "  This registers, in your user session:"
    say "    - Claude Code hooks in ~/.claude/settings.json (backed up first)"
    say "    - an OpenCode plugin symlink in ~/.config/opencode/plugin/"
    say "    - systemd user units: opencode-server, opencode-health.timer,"
    say "      ignis-voicestack, ignis-web, ignis-dream.timer, ignis-bench.timer"
    say "    - KDE global shortcut Meta+Alt+I"
    say ""
    confirm "Proceed?" || { warn "skipped host integrations"; return 0; }

    # install-voice.sh writes two .desktop files without creating the directory.
    run mkdir -p "${HOME}/.local/share/applications"
    run mkdir -p "${HOME}/.config/systemd/user"

    # Order matters, and each constraint is load-bearing:
    #  - voicestack before the web server: the ignis-web unit declares
    #    Wants=/After= it.
    #  - opencode-server before anything that calls llm.sh, or ensure_opencode
    #    nohups an unsupervised twin that fights the unit for port 4096.
    #  - voice before the web server: it assumes the voicemode flag and the
    #    .voice/agents state dirs already exist.
    #  - bench last: it exercises every other piece, so installing it earlier
    #    just produces failing hourly runs.
    step "  ignis-voicestack.service"
    run bash "${REPO_DIR}/scripts/install-voicestack-service.sh"

    step "  opencode-server.service + health timer"
    run bash "${REPO_DIR}/scripts/install-opencode-service.sh"

    step "  hooks, plugin, hotkey"
    run bash "${REPO_DIR}/scripts/install-voice.sh"

    # The browser front-end, which replaced the always-on desktop listener on
    # 2026-08-07. This slot used to install and `enable --now`
    # ignis-handsfree.service, which meant re-running the installer — the
    # documented way to repair a partial install — silently un-retired the
    # daemon that had been deliberately stopped. install-handsfree.sh is still
    # on disk for a manual rollback; it is simply no longer automatic.
    # System echo cancellation: the mic hears the room minus what this PC
    # plays (games, videos, Ignis himself), so PC audio cannot reach Ignis as
    # speech. Before the web server, so the page's mic is the cancelled one.
    step "  ignis-aec.service (echo cancellation)"
    run bash "${REPO_DIR}/scripts/install-aec-service.sh"

    step "  ignis-web.service"
    run bash "${REPO_DIR}/scripts/install-web-service.sh"

    step "  ignis-dream.timer"
    run bash "${REPO_DIR}/scripts/install-dream-timer.sh"

    step "  ignis-bench.timer"
    run bash "${REPO_DIR}/scripts/install-bench-timer.sh"

    # The projects file is seeded with the repo itself; make sure the seed points
    # at the real path rather than the sentinel.
    local projects="${HOME}/.config/voicemode/projects"
    if [ "$DRY_RUN" -eq 0 ] && [ -f "$projects" ] && grep -qF "$SENTINEL_PATH" "$projects" && [ "$SENTINEL_PATH" != "$REPO_DIR" ]; then
        sed -i "s|${SENTINEL_PATH}|${REPO_DIR}|g" "$projects"
        info "corrected the repo path in ${projects}"
    fi

    if ! have kbuildsycoca6; then
        warn "kbuildsycoca6 is absent, so the Meta+Alt+I shortcut was NOT registered. Bind them in your own desktop's shortcut settings — see docs/reference.md § Hotkeys do nothing."
    fi

    did "host integrations installed"
    info "already-running Claude Code sessions keep their old hook snapshot — restart them"
}

# ---------------------------------------------------------------------------
# Stage: validate
# ---------------------------------------------------------------------------

stage_validate() {
    step "Validation"

    if [ "$DRY_RUN" -eq 1 ]; then
        info "would run scripts/validate-voice.sh --quick and scripts/validate-ignis.sh --quick"
        return 0
    fi

    local failed=0

    info "speech round-trip"
    if "${REPO_DIR}/_speak_raw" "Installation complete." >/dev/null 2>&1; then
        ok "TTS spoke"
    else
        warn "TTS failed — run '${REPO_DIR}/speak -v \"test\"' to see why"
        failed=1
    fi

    if [ -f "${REPO_DIR}/.voice/stt-test.wav" ]; then
        info "transcription round-trip (first run loads the model, up to 2 min)"
        if "${REPO_DIR}/transcribe" "${REPO_DIR}/.voice/stt-test.wav" >/dev/null 2>&1; then
            ok "STT answered"
        else
            warn "STT failed — check .voice/stt-daemon.log"
            failed=1
        fi
    fi

    info "full validation suites"
    "${REPO_DIR}/scripts/validate-voice.sh" --quick || { warn "validate-voice.sh reported failures"; failed=1; }
    "${REPO_DIR}/scripts/validate-ignis.sh" --quick || { warn "validate-ignis.sh reported failures"; failed=1; }

    [ "$failed" -eq 0 ] && ok "validation passed"
}

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

main() {
    printf '%s\n' "${C_BOLD}Ignis voice stack installer${C_RESET}"
    [ "$DRY_RUN" -eq 1 ] && printf '%s(dry run — nothing will be changed)%s\n' "${C_YELLOW}" "${C_RESET}"

    local started=0
    [ -z "$FROM_STAGE" ] && started=1

    local s
    for s in "${STAGES[@]}"; do
        [ "$s" = "$FROM_STAGE" ] && started=1
        [ "$started" -eq 1 ] || continue
        should_run "$s" || { info "skipping stage: ${s}"; continue; }
        "stage_${s}"
    done

    say ""
    if [ "${#WARNINGS[@]}" -gt 0 ]; then
        printf '%s%d warning(s):%s\n' "${C_YELLOW}${C_BOLD}" "${#WARNINGS[@]}" "${C_RESET}"
        printf '  - %s\n' "${WARNINGS[@]}"
        say ""
    fi

    if [ "$DRY_RUN" -eq 1 ]; then
        say "Dry run finished. Re-run without --dry-run to apply."
        return 0
    fi

    cat <<EOF
${C_BOLD}Next steps${C_RESET}

  ${REPO_DIR}/speak --ignis "Reporting for duty."     # hear the voice
  ${REPO_DIR}/ignis --once "status report"            # test the controller
  ${REPO_DIR}/voicemode status                        # already on if 'services' ran

  Then say "Ignis, status report" out loud.

  Docs: README.md · docs/architecture.md · docs/reference.md
EOF
}

main
