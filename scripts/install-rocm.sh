#!/usr/bin/env bash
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

echo 'export PATH=$PATH:/opt/rocm/bin' >> /etc/profile.d/rocm.sh

echo "=== Installing PyTorch with ROCm 7.2 ==="
pip3 install torch torchvision torchaudio --index-url https://download.pytorch.org/whl/rocm7.2

apt-get clean
rm -rf /var/lib/apt/lists/*

echo "=== ROCm + PyTorch installation complete ==="
