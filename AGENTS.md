# TTS-AMD Project

## Distrobox Setup

This repo runs entirely inside an Ubuntu 22.04 distrobox container named `tts-amd`.

### Quick Start

```bash
./scripts/dbox.sh create    # Create & start the container (first time)
./scripts/dbox.sh enter     # Enter the container shell (cd's into repo dir)
./scripts/dbox.sh run <cmd> # Run a command inside the container
./scripts/dbox.sh status    # Check container status
./scripts/dbox.sh stop      # Stop the container
./scripts/dbox.sh rebuild   # Destroy & recreate from scratch
```

### Container Details

- **Name:** tts-amd
- **Image:** ubuntu:22.04
- **Packages:** build-essential, python3, python3-pip, python3-venv, git, wget, curl
- **Repo dir:** `/var/mnt/hdd/tts-amd` (bind-mounted from host)

### Customization

- Edit `scripts/init-container.sh` to add more packages to the container
- After editing init-container.sh, run `./scripts/dbox.sh rebuild` to apply changes

### All Commands Run in Container

Any build, run, or test commands should be executed inside the distrobox container. Use `./scripts/dbox.sh run <command>` or `./scripts/dbox.sh enter` first.
