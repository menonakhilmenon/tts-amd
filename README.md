# Ignis

A local voice assistant that drives coding agents. Open a browser tab and talk; Ignis works
out what you meant, puts Claude Code or OpenCode to work on your repositories, tells you
what they are doing, and answers in a fine-tuned voice.

Everything in the voice path runs on your own machine and GPU: speech synthesis,
transcription, command routing, spoken summaries and memory. What leaves the box is the
coding agents' own inference, plus one nightly memory-consolidation call to a cloud model
(with a local fallback).

```
   browser mic ─► local STT ─► clarify ─► route ─► bind ─► op ─► claude -p / opencode
                                                                     │
   browser speakers ◄── SNAC ◄── fine-tuned Orpheus ◄── summarize ◄──┘
```

## What it does

| | |
|---|---|
| **Listens** | A page at `http://127.0.0.1:8787/` owns the mic and speakers: push-to-talk or open mic, with the browser's echo cancellation so you can talk over him. Nothing listens or speaks while no tab is open. |
| **Understands** | Commands are freely phrased. A local Qwen3-30B-A3B repairs transcription damage against context, picks one operation, and asks one question if something essential is missing. |
| **Works** | Dispatches background Claude Code / OpenCode jobs, relays instructions into sessions you started yourself, reports what a job changed, undoes it (after a click), sets reminders. |
| **Shows** | The page carries a live board and map of projects, tasks and sessions, with buttons for every operation. |
| **Speaks** | A LoRA fine-tune of Orpheus 3B on Ollama (ROCm) plus a SNAC decoder, 24 kHz. |
| **Remembers** | Working, long-term and archival memory, consolidated nightly, with embedding recall. |

## Requirements

| | |
|---|---|
| **GPU** | AMD with ROCm and ≥16 GB VRAM. Developed on an RX 9070 XT (gfx1201), ROCm 7.2. NVIDIA is not supported: the container, Ollama runtime and PyTorch wheels are ROCm throughout. |
| **OS** | Linux with systemd user services, PipeWire, podman + distrobox. Developed on Fedora-family with KDE Plasma (KDE only matters for the Meta+Alt+I hotkey). |
| **Host tools** | `git curl jq flock setsid python3 systemctl podman distrobox pactl paplay parecord pw-record wpctl`; recommended `claude`, `opencode`, `wl-copy`, `notify-send`, `kbuildsycoca6`, `bc`, `kdeconnect-cli`. Be in the `render` and `video` groups. |
| **Disk** | About 60 GB (Qwen ~18 GB, voice GGUFs ~9 GB, ROCm + container ~15 GB). |
| **Accounts** | Claude Code and/or OpenCode, authenticated (`opencode auth login` also covers the dream's cloud model). |

**The voice weights are not in this repository** (gitignored GGUF, trained on commercial game
audio, not redistributable). Restore a backup into `orpheus/` or train your own — see
[orpheus/README.md](orpheus/README.md). Everything else works without them.

## Install

```bash
git clone https://github.com/menonakhilmenon/tts-amd.git && cd tts-amd
./install.sh --dry-run      # read the plan; nothing is changed
./install.sh
```

Stages, all idempotent (re-running is the supported repair): `preflight` (host checks) →
`relocate` (rewrites the baked-in repo path in ~65 tracked files to wherever you cloned;
expect a large diff) → `container` (ubuntu:22.04 distrobox with `/dev/kfd`, `/dev/dri`) →
`rocm` → `venv` (Python 3.12 `.venv`, then `scripts/ollama.sh fix-torch` to swap in ROCm
torch) → `ollama` (Ollama on port 8000, pulls Qwen3-30B-A3B and `qwen3-embedding:0.6b`, creates
`ignis-orpheus` if the GGUF is present) → `opencode` (writes the tool-less `oneshot` agent
into `~/.config/opencode/opencode.jsonc`) → `services` (Claude hooks, OpenCode plugin,
Meta+Alt+I, systemd units `ignis-voicestack`, `opencode-server` + health timer, `ignis-web`,
`ignis-dream.timer`, `ignis-bench.timer`) → `validate`. Use `--stage`, `--from`, `--skip`.
Restart Claude Code sessions that were running during install; hooks are snapshotted at
session start.

Then open `http://127.0.0.1:8787/`, click **Connect** (audio cannot start without a click),
allow the mic, and say "status report". From a shell:

```bash
./speak --ignis "Reporting for duty."     # hear the voice
./ignis --once "status report"            # test the controller
```

### Hotkeys on non-KDE desktops

The installer registers Meta+Alt+I → `<repo>/ignis --toggle` through KDE's `X-KDE-Shortcuts`
key; other desktops ignore it. Bind the same command yourself (GNOME custom shortcut, sway
`bindsym $mod+Mod1+i exec <repo>/ignis --toggle`, Hyprland `bind = SUPER ALT, I, exec, …`).

### Optional

- Phone pushes: `echo "ignis-$(openssl rand -hex 8)" > ~/.config/voicemode/ntfy-topic` and
  subscribe in the ntfy app, or pair KDE Connect.
- Parakeet STT: `scripts/fetch-stt-model.sh`, then `STT_ENGINE=parakeet`. Faster, but it
  emits no confidence scores, so every noise gate fails open.

## Daily use

Talk to the page. Ignis can report status, dispatch a task ("have claude fix the tests in
tts amd"), relay ("tell Locke to also update the docs"), read replies, stop, diff and undo
tasks, set reminders, and chat. Elevated permissions and undo are armed by voice and
confirmed only by the button on the page. Useful commands: `./ignis --once "<command>"`,
`./voicemode on|off|status`, `./ignis private on` inside a session you want Ignis to leave
alone, `scripts/ignis-gamemode.sh on|off` to hand the GPU to a game.

## Disaster recovery: what is not in git

| What | Where | If lost |
|---|---|---|
| **Ignis's memory** (long-term, archive, dream reports, fact ledger) | `.voice/agents/memory/` | Gone for good. Back this up first. |
| **Voice weights** `ignis-orpheus-{Q4_K_M,F16}-v11.gguf` (+ v11 LoRA/merged model/dataset dirs) | `orpheus/` | Retrain (`orpheus/README.md`); needs the FFXV game files and hours of GPU |
| Older voices (v7_2 rollback, v8-v10) | `/var/mnt/hdd/ignis-archive/orpheus/` | See `orpheus/ARCHIVED.md` |
| OpenCode config + provider auth (`opencode.jsonc` with the `oneshot` agent) | `~/.config/opencode/` | `./install.sh --stage opencode`, then `opencode auth login` |
| Projects list, ntfy topic, web token, voicemode flag | `~/.config/voicemode/` | `projects` is `name<TAB>dir` per line, re-seeded by install; the token regenerates |
| Claude hooks | `~/.claude/settings.json` (backup at `.bak-voice`) | `./install.sh --stage services` |
| Ollama models | `~/.ollama/` | `./install.sh --stage ollama` re-pulls; `ignis-orpheus` needs the GGUF |
| Container with ROCm | podman | `./install.sh --from container` (`dbox.sh rebuild` drops ROCm) |

Minimal backup: `.voice/agents/memory/`, `orpheus/*.gguf`, `~/.config/opencode/`,
`~/.config/voicemode/`. If you put an API key in `opencode.jsonc`, use `"{env:VAR}"` so the
backup does not carry it. `.voice/handsfree/*.wav` (acks for the retired wake-word listener)
regenerate with `orpheus/speak.py --text … --output`.

## Documentation

| | |
|---|---|
| [docs/architecture.md](docs/architecture.md) | How the pieces fit and why |
| [docs/reference.md](docs/reference.md) | Every command, script, env var and file; troubleshooting by symptom |
| [docs/command-protocol.md](docs/command-protocol.md) | The op layer: every operation, its arguments, guards, confirmations |
| [docs/web-protocol.md](docs/web-protocol.md) | Browser ↔ server ↔ daemon contract |
| [orpheus/README.md](orpheus/README.md) | The TTS model and fine-tuning |
| [AGENTS.md](AGENTS.md) | Dense brief and rules for coding agents working in this repo |

Built on [Orpheus TTS](https://huggingface.co/canopylabs/orpheus-3b-0.1-ft),
[SNAC](https://huggingface.co/hubertsiuzdak/snac_24khz),
[faster-whisper](https://github.com/SYSTRAN/faster-whisper),
[sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx), [Ollama](https://ollama.com),
[Qwen3-30B-A3B](https://huggingface.co/Qwen/Qwen3-30B-A3B-Instruct-2507) and
[distrobox](https://distrobox.it), each under its own license.
