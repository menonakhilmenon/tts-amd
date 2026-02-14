#!/bin/bash
set -e

CONTAINER_NAME="ml-rocm"
IMAGE_NAME="localhost/ml-rocm-backup"
BACKUP_DIR="${HOME}/ml-rocm-backups"
TIMESTAMP=$(date +%Y%m%d_%H%M%S)

mkdir -p "$BACKUP_DIR"

echo "==> Stopping container if running..."
distrobox-stop "$CONTAINER_NAME" 2>/dev/null || true

echo "==> Committing container to image..."
podman commit "$CONTAINER_NAME" "${IMAGE_NAME}:${TIMESTAMP}"
podman tag "${IMAGE_NAME}:${TIMESTAMP}" "${IMAGE_NAME}:latest"

echo "==> Exporting image to tar..."
podman save -o "${BACKUP_DIR}/ml-rocm-${TIMESTAMP}.tar" "${IMAGE_NAME}:${TIMESTAMP}"

echo "==> Compressing backup..."
gzip "${BACKUP_DIR}/ml-rocm-${TIMESTAMP}.tar"

echo "==> Done! Backup saved to: ${BACKUP_DIR}/ml-rocm-${TIMESTAMP}.tar.gz"
echo ""
echo "Available backups:"
ls -lh "$BACKUP_DIR"/*.tar.gz 2>/dev/null || echo "No backups found"
