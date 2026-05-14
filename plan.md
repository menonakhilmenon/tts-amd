# GPU Acceleration Plan for tts-amd Distrobox

**Date:** May 14, 2026
**GPU:** AMD Radeon RX 9070 XT (Navi 48 / RDNA4 / gfx1201)
**Host:** Bazzite (Fedora-based), kernel 6.19.14
**Container:** tts-amd (Ubuntu 22.04 via distrobox/podman)

## Context

The RX 9070 XT (RDNA4, gfx1201) is natively supported by ROCm 7.2.3 (stable, released May 4, 2026). No `HSA_OVERRIDE_GFX_VERSION` hacks are needed.

PyTorch has ROCm 7.2 wheels available (torch 2.11.0+ and 2.12.0) at `https://download.pytorch.org/whl/rocm7.2`.

## Step 1: Add GPU Device Passthrough to `distrobox.ini`

Add line:
```ini
additional_flags="--device=/dev/kfd --device=/dev/dri"
```

This passes `/dev/kfd` (AMD kernel fusion driver) and `/dev/dri/*` (render nodes) into the container. Without this, the container cannot see the GPU at all.

**Current state:** Container has `Devices: []` — no GPU access.

## Step 2: Add GPU Flags to `scripts/dbox.sh`

In the `check_container()` function, add `--additional-flags` to the `distrobox create` command:

```bash
--additional-flags "--device=/dev/kfd --device=/dev/dri" \
```

This ensures the CLI create path matches `distrobox.ini`.

## Step 3: Update `scripts/init-container.sh` — Install ROCm 7.2.3 + PyTorch

Append after the existing apt package installs:

### 3a. Register ROCm apt repository

```bash
wget https://repo.radeon.com/amdgpu-install/7.2.3/ubuntu/jammy/amdgpu-install_7.2.3.70203-1_all.deb
apt-get install -y ./amdgpu-install_7.2.3.70203-1_all.deb
```

### 3b. Install ROCm userspace

```bash
apt-get update
apt-get install -y rocm
```

The `rocm` metapackage pulls in all userspace libraries (HIP, rocBLAS, MIOpen, etc.).

**Important:** Do NOT install `amdgpu-dkms` (kernel driver) — the host kernel already handles GPU hardware.

### 3c. Configure library paths

```bash
echo "/opt/rocm/lib" > /etc/ld.so.conf.d/rocm.conf
echo "/opt/rocm/lib64" >> /etc/ld.so.conf.d/rocm.conf
ldconfig
```

### 3d. Set PATH

```bash
echo 'export PATH=$PATH:/opt/rocm/bin' >> /etc/profile.d/rocm.sh
```

### 3e. Install PyTorch with ROCm 7.2

```bash
pip3 install torch torchvision torchaudio --index-url https://download.pytorch.org/whl/rocm7.2
```

## Step 4: Rebuild Container

```bash
./scripts/dbox.sh rebuild
```

This destroys the old container (no GPU access, no ROCm) and recreates it with the new config.

## Step 5: Verify

```bash
# Check ROCm sees the GPU
./scripts/dbox.sh run "rocminfo | grep gfx"
# Expected: gfx1201

# Check PyTorch can use the GPU
./scripts/dbox.sh run "python3 -c 'import torch; print(torch.cuda.is_available(), torch.cuda.get_device_name(0))'"
# Expected: True AMD Radeon RX 9070 XT (or similar)
```

## Files Modified

| File | Change |
|---|---|
| `distrobox.ini` | Add `additional_flags` for GPU passthrough |
| `scripts/dbox.sh` | Add `--additional-flags` to `distrobox create` |
| `scripts/init-container.sh` | Add ROCm 7.2.3 repo, install rocm + PyTorch |

## Rollback

If something goes wrong, revert all three files and run `./scripts/dbox.sh rebuild` to get back to the original state.
