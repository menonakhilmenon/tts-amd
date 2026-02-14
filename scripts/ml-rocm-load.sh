#!/bin/bash
set -e

CONTAINER_NAME="ml-rocm"
IMAGE_NAME="localhost/ml-rocm-backup"
BACKUP_DIR="${HOME}/ml-rocm-backups"

echo "Available backups:"
ls -lht "$BACKUP_DIR"/*.tar.gz 2>/dev/null || { echo "No backups found in $BACKUP_DIR"; exit 1; }

if [ -z "$1" ]; then
    echo ""
    echo "Usage: $0 <backup-file.tar.gz>"
    echo "       $0 latest  (uses most recent backup)"
    exit 1
fi

if [ "$1" = "latest" ]; then
    BACKUP_FILE=$(ls -t "$BACKUP_DIR"/*.tar.gz 2>/dev/null | head -1)
    if [ -z "$BACKUP_FILE" ]; then
        echo "No backups found"
        exit 1
    fi
else
    BACKUP_FILE="$1"
fi

if [ ! -f "$BACKUP_FILE" ]; then
    echo "Backup file not found: $BACKUP_FILE"
    exit 1
fi

echo "==> Loading backup: $BACKUP_FILE"

echo "==> Removing existing container..."
distrobox rm -f "$CONTAINER_NAME" 2>/dev/null || true
podman rm -f "$CONTAINER_NAME" 2>/dev/null || true

echo "==> Loading image from backup..."
TEMP_TAR="${BACKUP_FILE%.gz}"
gunzip -c "$BACKUP_FILE" > "$TEMP_TAR"
podman load -i "$TEMP_TAR"
rm "$TEMP_TAR"

echo "==> Creating distrobox from loaded image..."
distrobox create --name "$CONTAINER_NAME" \
    --image "${IMAGE_NAME}:latest" \
    --additional-flags "--device=/dev/kfd --device=/dev/dri --group-add=video --security-opt seccomp=unconfined"

echo "==> Done! Enter with: distrobox enter $CONTAINER_NAME"
