#!/usr/bin/env bash
# Base apt layer for the tts-amd distrobox. Run automatically as the
# container's init hook (see distrobox.ini / scripts/dbox.sh).
#
# Deliberately NOT `set -e`. distrobox tears the container down when an init
# hook exits non-zero, so a hard failure here makes the container un-startable
# — and therefore un-repairable, because you cannot get a shell inside it to
# fix whatever broke. An interrupted dpkg is enough to trigger that, and the
# result is a boot loop that looks like the container "just stops".
#
# So: heal what we can, warn about the rest, and always exit 0.
set -uo pipefail

CONTAINER_NAME="tts-amd"

echo "=== Initializing ${CONTAINER_NAME} container ==="

# Self-heal an interrupted dpkg before anything else touches apt. Restrict
# locale generation first: the locales postinst regenerates every locale in
# /etc/locale.gen, which takes long enough that the init hook can be killed
# part-way through, leaving dpkg interrupted all over again.
if ! apt-get check >/dev/null 2>&1; then
    echo "--- apt is in a broken state; attempting repair ---"
    printf 'en_US.UTF-8 UTF-8\n' > /etc/locale.gen
    echo "locales locales/locales_to_be_generated multiselect en_US.UTF-8 UTF-8" \
        | debconf-set-selections 2>/dev/null || true
    DEBIAN_FRONTEND=noninteractive dpkg --configure -a || true
    apt-get -f install -y || true
    if apt-get check >/dev/null 2>&1; then
        echo "--- apt repaired ---"
    else
        echo "WARNING: apt is still broken. Package installs below will fail."
        echo "         Repair by hand with: sudo dpkg --configure -a"
    fi
fi

export DEBIAN_FRONTEND=noninteractive

apt-get update || echo "WARNING: apt-get update failed"
apt-get upgrade -y || echo "WARNING: apt-get upgrade failed"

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
    ffmpeg \
    || echo "WARNING: some base packages failed to install"

python3 --version || true
pip3 --version || true

apt-get clean || true
rm -rf /var/lib/apt/lists/* || true

echo "=== ${CONTAINER_NAME} base container initialized ==="
echo "=== Run scripts/install-rocm.sh as root to add ROCm + PyTorch ==="

# Always succeed: see the note at the top.
exit 0
