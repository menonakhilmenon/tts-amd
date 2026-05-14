#!/usr/bin/env bash
set -euo pipefail

CONTAINER_NAME="tts-amd"
REPO_DIR="/var/mnt/hdd/tts-amd"

check_container() {
    if ! distrobox list 2>/dev/null | grep -q "${CONTAINER_NAME}"; then
        echo "Container '${CONTAINER_NAME}' not found. Creating..."
        distrobox create \
            --name "${CONTAINER_NAME}" \
            --image ubuntu:22.04 \
            --additional-packages "git wget curl" \
            --additional-flags "--device=/dev/kfd --device=/dev/dri" \
            --volume "${REPO_DIR}:${REPO_DIR}" \
            --init-hooks "bash ${REPO_DIR}/scripts/init-container.sh"
        echo "Container '${CONTAINER_NAME}' created."
    fi

    if ! distrobox list 2>/dev/null | grep "${CONTAINER_NAME}" | grep -q "Up"; then
        echo "Starting container '${CONTAINER_NAME}'..."
        podman start "${CONTAINER_NAME}"
    fi
}

usage() {
    echo "Usage: $(basename "$0") <command> [args...]"
    echo ""
    echo "Commands:"
    echo "  create     Create the distrobox container"
    echo "  enter      Enter the container shell"
    echo "  run <cmd>  Run a command inside the container"
    echo "  stop       Stop the container"
    echo "  rm         Remove the container"
    echo "  rebuild    Destroy and recreate the container"
    echo "  status     Show container status"
    echo ""
    echo "If no command is given, defaults to 'enter'."
}

case "${1:-enter}" in
    create)
        check_container
        ;;
    enter)
        check_container
        distrobox enter "${CONTAINER_NAME}" -- sh -c "cd ${REPO_DIR} && exec \$SHELL"
        ;;
    run)
        check_container
        shift
        distrobox enter "${CONTAINER_NAME}" -- sh -c "cd ${REPO_DIR} && $*"
        ;;
    stop)
        distrobox stop "${CONTAINER_NAME}"
        ;;
    rm)
        distrobox stop "${CONTAINER_NAME}" 2>/dev/null || true
        distrobox rm "${CONTAINER_NAME}" -f
        ;;
    rebuild)
        distrobox stop "${CONTAINER_NAME}" 2>/dev/null || true
        distrobox rm "${CONTAINER_NAME}" -f 2>/dev/null || true
        check_container
        ;;
    status)
        distrobox list | grep -E "NAME|${CONTAINER_NAME}" || echo "Container '${CONTAINER_NAME}' not found."
        ;;
    *)
        usage
        exit 1
        ;;
esac
