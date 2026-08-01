#!/usr/bin/env bash
# Install ROCm inside the tts-amd container. Run as root:
#   scripts/dbox.sh run "sudo bash <repo>/scripts/install-rocm.sh"
# or, via the installer:
#   ./install.sh --stage rocm
#
# This provides the ROCm *system libraries* that the GPU wheels link against.
# It deliberately does NOT install PyTorch: nothing in this project runs the
# container's system python3 (it is only used for stdlib helpers). Every GPU
# workload runs the project venv at <repo>/.venv, which gets its ROCm PyTorch
# from `scripts/ollama.sh fix-torch` during the installer's venv stage. Doing
# it here as well meant a redundant ~6 GB download into an interpreter nothing
# imports from.
set -euo pipefail

echo "=== Installing ROCm 7.2.3 ==="
cd /tmp

wget -q https://repo.radeon.com/amdgpu-install/7.2.3/ubuntu/jammy/amdgpu-install_7.2.3.70203-1_all.deb
apt-get install -y ./amdgpu-install_7.2.3.70203-1_all.deb
rm -f amdgpu-install_7.2.3.70203-1_all.deb

apt-get update
apt-get install -y rocm

echo "/opt/rocm/lib" > /etc/ld.so.conf.d/rocm.conf
echo "/opt/rocm/lib64" >> /etc/ld.so.conf.d/rocm.conf
ldconfig

# Idempotent: this script is safe to re-run, so do not append a duplicate line.
grep -qs '/opt/rocm/bin' /etc/profile.d/rocm.sh 2>/dev/null \
    || echo 'export PATH=$PATH:/opt/rocm/bin' >> /etc/profile.d/rocm.sh

apt-get clean
rm -rf /var/lib/apt/lists/*

# Fail loudly here rather than letting the venv stage report a confusing
# "(null): No such file or directory" from the dynamic loader later on.
if [ ! -d /opt/rocm/lib ]; then
    echo "ERROR: /opt/rocm/lib is missing after install" >&2
    exit 1
fi

echo "=== ROCm installed ==="
/opt/rocm/bin/rocminfo 2>/dev/null | grep -m1 "Marketing Name" || \
    echo "note: rocminfo reported no GPU — check /dev/kfd passthrough"
echo "=== PyTorch for the venv comes from: scripts/ollama.sh fix-torch ==="
