#!/usr/bin/env bash
set -euo pipefail

CONTAINER_NAME="tts-amd"

echo "=== Initializing ${CONTAINER_NAME} container ==="

apt-get update
apt-get upgrade -y

apt-get install -y \
    build-essential \
    python3 \
    python3-pip \
    python3-venv \
    python3-dev \
    git \
    wget \
    curl \
    ca-certificates \
    gnupg \
    portaudio19-dev \
    pulseaudio-utils \
    ffmpeg

python3 --version
pip3 --version

apt-get clean
rm -rf /var/lib/apt/lists/*

echo "=== ${CONTAINER_NAME} base container initialized ==="
echo "=== Run scripts/install-rocm.sh as root to add ROCm + PyTorch ==="
