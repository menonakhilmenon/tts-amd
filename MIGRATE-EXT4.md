# Getting tts-amd off ntfs3 (plan, 2026-07-18)

Why: this disk (`/dev/sda2`, NTFS, mounted ntfs3) wedges inodes into
unkillable D-state under concurrent O_TRUNC (2026-07-17 incident,
AGENTS.md) — every daemon log and lock file on it is one bug away from
a forced reboot. The append-only workarounds contain the risk; moving
the project off ntfs3 removes it.

## The cheap plan (recommended): move only tts-amd to the NVMe

Discovered while planning: **no repartitioning is needed.**
`/var/mnt/storage` (`/dev/nvme1n1p2`, ext4) has ~428G free; tts-amd is
88G. Moving it there kills the ntfs3 risk for the project entirely and
puts the working tree + models on NVMe instead of a spinning disk
(faster model loads, git, training I/O). The Steam library and other
data stay on the HDD — games don't run the failure pattern (concurrent
truncates from daemons) and FFXV stays installed for future mining.

The path `/var/mnt/hdd/tts-amd` is hardcoded in ~30 files (see
REPRODUCE.md §3) — solved with a bind mount, zero code changes.

### Steps (~30 min, akhil at the keyboard)

```bash
# 0. Stop everything that writes to the tree
systemctl --user stop ignis-handsfree opencode-server opencode-health.timer
scripts/ollama.sh stop        # also stops MioTTS
P='transcribe.py serve'; pkill -f "$P"; P='speak.py serve'; pkill -f "$P"

# 1. Copy (HDD -> NVMe, ~88G; expect 10-20 min)
sudo rsync -aHAX --info=progress2 /var/mnt/hdd/tts-amd/ /var/mnt/storage/tts-amd/

# 2. Verify (quick spot check + git integrity)
diff <(cd /var/mnt/hdd/tts-amd && git status --porcelain) \
     <(cd /var/mnt/storage/tts-amd && git status --porcelain)
cd /var/mnt/storage/tts-amd && git fsck --no-dangling

# 3. Keep the old path alive via bind mount
sudo mv /var/mnt/hdd/tts-amd /var/mnt/hdd/tts-amd.ntfs-old
sudo mkdir /var/mnt/hdd/tts-amd
echo '/var/mnt/storage/tts-amd /var/mnt/hdd/tts-amd none bind 0 0' | sudo tee -a /etc/fstab
sudo systemctl daemon-reload && sudo mount /var/mnt/hdd/tts-amd

# 4. Restart the stack; the distrobox container must be restarted so it
#    sees the new mount (it maps the host root at /run/host)
podman stop tts-amd
systemctl --user start opencode-server opencode-health.timer ignis-handsfree
scripts/ollama.sh start
bash scripts/validate-ignis.sh          # expect 30/30

# 5. After a few good days: delete the old copy
sudo rm -rf /var/mnt/hdd/tts-amd.ntfs-old
```

Rollback at any point before step 5: unmount the bind, remove the
fstab line, `mv tts-amd.ntfs-old` back.

### Gotchas

- **rsync trailing slashes matter** (as written: contents into contents).
- The dead inode `orpheus/.stt-daemon.log` from the 2026-07-17 wedge
  may refuse to copy or delete — `--exclude` it if rsync stalls; it is
  dead weight, nothing references it anymore.
- The worktree under `.claude/worktrees/` travels with the repo; git
  worktree metadata uses absolute paths that still resolve through the
  bind mount — verify with `git worktree list` after step 3.
- `nvme0n1` ("Hyperspace", ext4, unmounted) is another candidate
  destination if storage fills — check its size/contents first.
- Full-disk NTFS→ext4 conversion of sda2 stays possible later
  (2.1T free allows shrink+new-partition juggling) but buys little
  once tts-amd is off it; Steam-on-NTFS already works.

## Status

- [ ] akhil reviews plan
- [ ] execute (needs sudo + service downtime, not autonomous-safe)
