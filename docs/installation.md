# Installation

From `git clone` to a talking machine. If you just want the short version, it is
`./install.sh` — this page explains what that does, what it puts on your system,
and how to do any of it by hand.

- [Before you start](#before-you-start)
- [Host prerequisites](#host-prerequisites)
- [Install](#install)
- [What each stage does](#what-each-stage-does)
- [Path relocation](#path-relocation)
- [What lands outside the repo](#what-lands-outside-the-repo)
- [Things the installer cannot do for you](#things-the-installer-cannot-do-for-you)
- [Verifying](#verifying)
- [Manual installation](#manual-installation)
- [Uninstalling](#uninstalling)

---

## Before you start

Three things are worth knowing before you spend an hour on this.

**The GPU path is ROCm, end to end.** The container passes `/dev/kfd` and
`/dev/dri`, Ollama uses its ROCm runtime, and PyTorch comes from the ROCm wheel
index. This is not a setting. An NVIDIA machine needs real porting work, not
configuration.

**The fine-tuned voice weights are not in the repository.** They are gitignored
GGUF files of several gigabytes, and the Ignis voice was trained on audio from a
commercial game, so it cannot be redistributed. Everything else installs and
works without them — you simply get no Ignis voice until you restore a backup or
train your own. See [training.md](training.md).

**The repo path is baked into the tree.** Around sixty-five files carry the
author's checkout path as a string literal: shell scripts, Python modules, the
Ollama `Modelfile`, the distrobox definition, and the systemd unit templates.
The installer rewrites it to wherever you cloned. See [path
relocation](#path-relocation).

---

## Host prerequisites

The installer's `preflight` stage checks all of these and tells you exactly what
is missing, so you can also just run it and read the output.

**Required.** Install these before you start; the installer will refuse to
continue without them.

| Command | Comes from | Used for |
|---|---|---|
| `git`, `curl`, `jq` | — | Everything. `jq` in particular is load-bearing in every hook. |
| `podman`, `distrobox` | `podman`, `distrobox` | The ROCm container |
| `systemctl` | systemd | The user services |
| `flock`, `setsid` | `util-linux` | Speech serialization; surviving hook teardown |
| `python3` | — | The controller and memory run on host Python, with no third-party packages |
| `pactl`, `paplay`, `parecord` | `pulseaudio-utils` | Playback, capture, stream volumes |
| `pw-record`, `wpctl` | `pipewire-utils`, `wireplumber` | Capture, and resolving the mic node id |

**Strongly recommended.** Each of these has a visible feature behind it.

| Command | Comes from | Without it |
|---|---|---|
| `claude` | [Claude Code](https://claude.com/claude-code) | No Claude dispatch, relay, or hooks |
| `opencode` | [opencode](https://opencode.ai) | No OpenCode agent, and no cloud LLM fallback |
| `ydotool`, `ydotoold` | `ydotool` | The dictation hotkey cannot type |
| `wl-copy` | `wl-clipboard` | `listen --copy` does nothing |
| `notify-send` | `libnotify` | No desktop notifications |
| `kbuildsycoca6` | `kf6-kservice` | Global hotkeys are not registered (KDE only) |
| `bc` | `bc` | The latency benchmark cannot compute |
| `kdeconnect-cli` | `kdeconnect` | Phone notifications fall back to ntfy |

On Fedora-family:

```bash
sudo dnf install -y git curl jq podman distrobox util-linux \
    pulseaudio-utils pipewire-utils wireplumber \
    ydotool wl-clipboard libnotify bc
```

On Debian-family:

```bash
sudo apt install -y git curl jq podman distrobox util-linux \
    pulseaudio-utils pipewire-bin wireplumber \
    ydotool wl-clipboard libnotify-bin bc
```

You also need to be in the groups that grant GPU access — usually `render` and
`video` — and to log out and back in afterwards:

```bash
sudo usermod -aG render,video "$USER"
```

---

## Install

```bash
git clone https://github.com/menonakhilmenon/tts-amd.git
cd tts-amd
./install.sh --dry-run
./install.sh
```

`--dry-run` prints every command it would run and changes nothing. It is worth
reading once before the real run, because the `services` stage writes into your
home directory and your systemd user session.

Useful flags:

| Flag | Effect |
|---|---|
| `--dry-run` | Print the plan, touch nothing |
| `--yes`, `-y` | Never prompt — for unattended runs |
| `--stage <name>` | Run exactly one stage |
| `--from <name>` | Start at a stage and run everything after it |
| `--skip <name>` | Skip a stage; repeatable |
| `--list-stages` | Print the stage names |

Every stage is idempotent. Re-running the installer after a failure is the
supported way to repair a partial install — it detects what is already in place
and moves on.

Expect the whole thing to take a while. The container base layer is a few
minutes, ROCm is twenty to forty, and pulling a 30B model depends entirely on
your connection.

---

## What each stage does

### `preflight`

Checks host commands, GPU device nodes, group membership, `/dev/uinput`
writability, the desktop environment, the filesystem type, free disk space, and
whether anything is already listening on the ports. It fails on missing required
commands and warns about everything else. It changes nothing.

### `relocate`

Rewrites the baked-in repo path. See [below](#path-relocation).

### `container`

Creates the `tts-amd` distrobox: Ubuntu 22.04, `--device=/dev/kfd
--device=/dev/dri`, with the repo bind-mounted at the same path inside and out.
Its init hook installs the apt base layer — compilers, Python, `portaudio19-dev`,
`pulseaudio-utils`, `ffmpeg`. The `pulseaudio-utils` package is what lets the
container play and record against the host's PipeWire.

### `rocm`

Runs `scripts/install-rocm.sh` inside the container as root: ROCm 7.2.3 from
AMD's installer, the loader configuration under `/etc/ld.so.conf.d/`, and ROCm
PyTorch. This is the long one.

### `venv`

Creates `.venv` and installs `requirements/runtime.txt` into it.

The interpreter is pinned to **Python 3.12** rather than inherited from the base
image. The container is Ubuntu 22.04, whose system `python3` is 3.10, and this stack
is developed and tested on 3.12. The stage installs `uv` into the container if it is
missing and creates the venv with `uv venv --python 3.12`, which fetches the
interpreter itself, so the venv does not depend on which Ubuntu the container happens
to be built from. If a venv already exists, the stage checks its version and warns if
it is older — delete `.venv` and re-run the stage to rebuild it.

Then it runs `scripts/ollama.sh fix-torch`, and this step is not optional. `snac`
depends on `torch`, and pip resolves that to the CUDA build from PyPI, which
cannot see an AMD card. `fix-torch` reinstalls torch from the ROCm wheel index in
place. **Re-run it any time you rebuild the venv**, because anything that
re-resolves dependencies will quietly put the CUDA build back.

The stage finishes by checking that torch can actually see the GPU, and warns if
it cannot — the symptom otherwise is simply very slow speech, with no error.

### `ollama`

Installs Ollama with its ROCm runtime into `~/.local`, starts it **on port
8000** — not the default 11434 — and pulls the models:

| Model | Role | Size |
|---|---|---|
| `hf.co/unsloth/Qwen3-30B-A3B-Instruct-2507-GGUF:Q4_K_M` | Routing, clarification, spoken prose | ~18 GB |
| `llama3.2:3b` | Fast intent routing only | ~2 GB |
| `nomic-embed-text` | Memory recall embeddings | ~275 MB |
| `ignis-orpheus` | The voice, built locally from your GGUF | ~2 GB |

The last one is created from `orpheus/Modelfile.ignis`, whose `FROM` line points
at a `.gguf` by absolute path. If that file is not there — and on a fresh clone
it will not be — the stage warns and continues. Everything else still works;
there is simply no voice.

### `opencode`

Writes `~/.config/opencode/opencode.jsonc` with a tool-less `oneshot` agent, if
you do not already have one.

This is not cosmetic. Every internal LLM call in the pipeline runs `opencode run
--agent oneshot`. Without a tool-less agent, the default agent has bash
available and will sometimes *act on* a prompt rather than answering it — it has
been observed running `./speak` itself, server-side, producing phantom speech and
apparent minutes-long stalls.

If you already have that file, the installer will not modify it; it tells you
what to add.

### `services`

The host integrations, in dependency order. This is the stage that writes outside
the repo, so it asks first. See [what lands outside the
repo](#what-lands-outside-the-repo).

The order is not arbitrary:

1. **`ignis-voicestack.service`** first, because the hands-free unit declares
   `Wants=`/`After=` on it.
2. **`opencode-server.service`** before anything that makes an LLM call —
   otherwise the LLM helper starts its own unsupervised server, which then fights
   the unit for port 4096.
3. **`install-voice.sh`** before hands-free, because hands-free assumes the
   voicemode flag and the `.voice/agents/` state directories already exist.
4. **`ignis-bench.timer`** last, because the benchmark exercises everything else;
   installed earlier it just produces failing hourly runs.

### `validate`

Speaks a line, transcribes a file, then runs `scripts/validate-voice.sh --quick`
and `scripts/validate-ignis.sh --quick`. Failures are reported, not fatal.

---

## Path relocation

Every script in this repository resolves the repo through a `REPO_DIR` constant
containing an absolute path, rather than deriving it from its own location. The
same literal also appears in the Ollama `Modelfile`, `distrobox.ini`, the systemd
unit templates inside the installer scripts, and the OpenCode plugin.

The `relocate` stage rewrites that literal to wherever you actually cloned. It:

- reads the currently-baked path back out of the tree, so relocating a second
  time works;
- enumerates **tracked** files only, via `git ls-files`, so it can never touch
  `.git`, model weights, virtualenvs, or runtime state;
- skips binary files;
- edits with `sed -i`, which writes a temporary file and renames — also the safe
  pattern on ntfs3;
- is a no-op when the path already matches.

Two consequences worth expecting:

**It produces a large `git diff`.** Sixty-five files change. On your own fork,
commit it. If you intend to pull upstream changes, `git stash` the relocation
first, pull, then re-run `./install.sh --stage relocate`.

**Untracked generated files may still hold the old path.** These are logs and
runtime state and are almost always harmless; the installer counts them and says
so.

---

## What lands outside the repo

Everything below is created in your home directory or your systemd user session.
Nothing needs root, and nothing is installed system-wide.

### systemd user units

All under `~/.config/systemd/user/`.

| Unit | Purpose | Without it |
|---|---|---|
| `ydotoold.service` | Virtual keyboard daemon | The dictation hotkey cannot type |
| `ignis-voicestack.service` | Brings Ollama up at login, with retries | Manual start after every reboot; the front-end comes up with no brain |
| `ignis-web.service` | The browser front-end at `127.0.0.1:8787` — the primary way to talk to Ignis | No page to open; the hotkeys and CLI paths still work |
| `opencode-server.service` | Shared OpenCode server on port 4096 | Internal LLM calls fail or fall back |
| `opencode-health.service` + `.timer` | Restarts the server when it is unreachable, slow, or over a day old | The server degrades over days |
| `ignis-dream.service` + `.timer` | Nightly memory consolidation at 03:30 | Long-term memory stops growing |
| `ignis-bench.service` + `.timer` | Hourly latency benchmark | Latency regressions go unnoticed |

Reminders are scheduled at runtime as transient `systemd-run` units and clean
themselves up.

One more unit exists that a fresh install no longer creates:
`ignis-handsfree.service`, the retired desktop wake-word listener. `install.sh` used
to install and enable it, which meant re-running the installer un-retired it; it is
now a manual rollback step (`scripts/install-handsfree.sh`) — see
[below](#the-browser-front-end-now-the-primary-way-to-talk-to-ignis).

### Files

| Path | What it is |
|---|---|
| `~/.claude/settings.json` | Claude Code hooks. Backed up to `.bak-voice` first, then merged with `jq` — your other settings are preserved. |
| `~/.config/opencode/plugin/voice.js` | Symlink into the repo, so edits take effect on the next OpenCode start |
| `~/.config/opencode/opencode.jsonc` | The tool-less `oneshot` agent |
| `~/.config/voicemode/enabled` | The global speech switch. Its *existence* is the value. |
| `~/.config/voicemode/projects` | `name<TAB>directory`, one per line — how Ignis resolves a spoken project name |
| `~/.local/share/applications/net.local.voice-listen.desktop` | Meta+Alt+V |
| `~/.local/share/applications/net.local.ignis.desktop` | Meta+Alt+I |
| `~/.local/bin/ollama`, `~/.ollama/` | Ollama binary, ROCm runtime, and models |

### Claude Code hooks

Four hooks are registered. One detail is load-bearing: **the `Stop` hook must be
synchronous.** It is what delivers relayed instructions back into a running
Claude session, by emitting a `{"decision":"block"}` JSON response — and the
output of an async hook is discarded, which breaks the relay silently. Do not add
`"async": true` to it.

Claude Code snapshots hooks when a session starts, so **sessions already running
when you install keep the old behaviour**. Restart them.

---

## Things the installer cannot do for you

### ydotool and `/dev/uinput`

Typing a transcript into the focused window means synthesizing key events. Under
Wayland there is no `xdotool` equivalent, so `ydotool` does it through a kernel
`uinput` virtual keyboard, and `ydotoold` needs write access to `/dev/uinput`.

Some distributions ship udev rules that grant the active seat user an ACL on it,
in which case this already works. Many do not. If preflight warns that
`/dev/uinput` is not writable:

```bash
sudo tee /etc/udev/rules.d/80-uinput.rules <<'EOF'
KERNEL=="uinput", GROUP="input", MODE="0660", OPTIONS+="static_node=uinput"
EOF
sudo usermod -aG input "$USER"
sudo udevadm control --reload-rules && sudo udevadm trigger
# log out and back in
```

Note that `systemctl --user status ydotoold` shows the unit as active even when
injection is failing on permissions, so a green unit is not proof. Test it:

```bash
YDOTOOL_SOCKET=/run/user/$(id -u)/.ydotool_socket ydotool type "hello"
```

### Hotkeys on non-KDE desktops

The two global shortcuts are registered by writing `.desktop` files carrying an
`X-KDE-Shortcuts` key and rebuilding KDE's application cache. That key is a KDE
extension; GNOME, sway, Hyprland, i3 and XFCE all ignore it.

The installer warns when `kbuildsycoca6` is absent, but on a non-KDE desktop it
otherwise succeeds while registering nothing. Bind these two commands yourself:

| Shortcut | Command |
|---|---|
| Meta+Alt+V | `<repo>/listen --toggle --type --notify` |
| Meta+Alt+I | `<repo>/ignis --toggle` |

| Desktop | How |
|---|---|
| GNOME | Settings → Keyboard → Custom Shortcuts, or `gsettings` under `org.gnome.settings-daemon.plugins.media-keys custom-keybindings` |
| sway / i3 | `bindsym $mod+Mod1+v exec <repo>/listen --toggle --type --notify` |
| Hyprland | `bind = SUPER ALT, V, exec, <repo>/listen --toggle --type --notify` |
| XFCE | `xfconf-query -c xfce4-keyboard-shortcuts -p '/commands/custom/<Super><Alt>v' -n -t string -s '<repo>/listen --toggle --type --notify'` |
| Anything | `keyd`, `swhkd`, or another evdev hotkey daemon |

### Authenticating the agents

```bash
claude          # sign in once
opencode auth login
```

The pipeline's cloud fallback expects an OpenCode-configured provider. Which
model it uses is set by `IGNIS_CLARIFY_MODEL` and `IGNIS_DREAM_MODEL` — see
[configuration.md](configuration.md).

If you put an API key in `opencode.jsonc`, use the `"{env:YOUR_VAR}"` form rather
than the literal key. That file is on the backup list and travels with any backup
you copy around.

### The voice weights

`orpheus/Modelfile.ignis` points at a `.gguf` that is not in the repository.
Either restore one from a backup into `orpheus/` and re-run:

```bash
./install.sh --stage ollama
```

or train your own — see [training.md](training.md).

### Phone notifications (optional)

`scripts/notify-phone.sh` tries KDE Connect first, then ntfy, then does nothing.
For ntfy:

```bash
mkdir -p ~/.config/voicemode
echo "ignis-$(openssl rand -hex 8)" > ~/.config/voicemode/ntfy-topic
```

Subscribe to that topic in the ntfy app. The name is long and random on purpose —
public ntfy topics are guessable by design.

### The browser front-end (now the primary way to talk to Ignis)

`scripts/ignis-web.py` and the `web/` page are the primary way to talk to Ignis — a
browser tab owns the microphone and speakers instead of PipeWire. The `venv` stage
installs its Python dependencies (`fastapi`, `uvicorn`, `websockets` are in
`requirements/runtime.txt`) and the service stage installs the systemd unit, so a fresh
clone gets it. To install or repair just the unit by hand:

```bash
scripts/install-web-service.sh
```

Running it does **not** touch or disable
`ignis-handsfree.service` or the hotkeys. On this machine the always-on desktop listener
(`ignis-handsfree.service`) has separately been retired (`disable`d and stopped,
2026-08-07): the browser's own echo cancellation was the biggest open question in the
design and it has been confirmed with a real talk-over-him test in the room to correctly
replace PipeWire's hand-tuned `module-echo-cancel`, with no double-processing regression
(`docs/web-migration.md` §5.1). The hotkeys (`listen --toggle --type`, `listen`, `speak`,
`ignis --toggle`) were not part of that retirement and still work exactly as before.

Once the service is running, open `http://127.0.0.1:8787/` in a browser on this machine,
click "Connect" (an `AudioContext` cannot start without a user gesture, so there is no
auto-connect), and grant the microphone permission prompt on first use. Full interface
contract: [web-protocol.md](web-protocol.md). Rationale and the phased build that got it
here: [web-migration.md](web-migration.md).

### The Parakeet recognition engine (optional)

The default engine downloads its own weights on first use. If you want the
alternative:

```bash
scripts/fetch-stt-model.sh
STT_ENGINE=parakeet ./transcribe some.wav
```

It is faster, but it emits no per-word confidence, and every confidence-based
noise gate downstream fails open without one. Keep the default unless you have
measured that the trade is worth it.

---

## Verifying

```bash
./speak -v "Testing one two three."     # -v, or failures are silent
./transcribe .voice/stt-test.wav
./ignis --once "status report"
./scripts/validate-voice.sh
./scripts/validate-ignis.sh
./scripts/bench-voice.sh                # stage-by-stage latency
systemctl --user status ignis-handsfree opencode-server ydotoold
```

Then say "Ignis, status report" out loud.

The `services` stage already ran `voicemode on` for you, so hook-driven speech is
live. If you installed by hand, or you have turned it off since, run it yourself:

```bash
voicemode on          # voicemode status  to check
```

An `agentspeak` call with voicemode off is a silent no-op — exit 0, no message —
which is the single most common "why is it not talking".

If something is wrong, [troubleshooting.md](troubleshooting.md) is organized by
symptom.

---

## Manual installation

If you would rather not run the installer, this is the same sequence by hand.
The ordering constraints in [the services stage](#services) all still apply.

```bash
# 1. clone, and rewrite the baked-in path
git clone https://github.com/menonakhilmenon/tts-amd.git ~/tts-amd
cd ~/tts-amd
./install.sh --stage relocate

# 2. container and GPU runtime
./scripts/dbox.sh create
./scripts/dbox.sh run "sudo bash $PWD/scripts/install-rocm.sh"

# 3. python environment — pinned to 3.12; the container's system python is 3.10
./scripts/dbox.sh run "command -v uv || curl -LsSf https://astral.sh/uv/install.sh | sh"
./scripts/dbox.sh run "cd $PWD && uv venv --python 3.12"
./scripts/dbox.sh run "$PWD/.venv/bin/python -m pip install -r $PWD/requirements/runtime.txt"
./scripts/ollama.sh fix-torch            # MUST come after any pip install

# 4. ollama and models
./scripts/ollama.sh install
./scripts/ollama.sh start
export OLLAMA_HOST=localhost:8000
ollama pull llama3.2:3b
ollama pull nomic-embed-text
ollama pull hf.co/unsloth/Qwen3-30B-A3B-Instruct-2507-GGUF:Q4_K_M
( cd orpheus && ollama create ignis-orpheus -f Modelfile.ignis )   # needs the gguf

# 5. host integrations, in this order
mkdir -p ~/.local/share/applications ~/.config/systemd/user
bash scripts/install-voicestack-service.sh
bash scripts/install-opencode-service.sh
bash scripts/install-voice.sh
bash scripts/install-handsfree.sh
bash scripts/install-dream-timer.sh
bash scripts/install-bench-timer.sh
```

You will also need to create `~/.config/opencode/opencode.jsonc` with the
tool-less agent:

```jsonc
{
  "agent": {
    "oneshot": {
      "description": "Tool-less one-shot answers for the voice pipeline",
      "mode": "primary",
      "tools": { "*": false }
    }
  }
}
```

---

## Uninstalling

There is no uninstall script. To remove the host integrations:

```bash
systemctl --user disable --now \
    ignis-handsfree.service ignis-voicestack.service \
    opencode-server.service opencode-health.timer \
    ignis-dream.timer ignis-bench.timer ydotoold.service
rm -f ~/.config/systemd/user/{ignis-*,opencode-*,ydotoold}.{service,timer}
systemctl --user daemon-reload

rm -f ~/.config/opencode/plugin/voice.js
rm -f ~/.local/share/applications/net.local.{voice-listen,ignis}.desktop
kbuildsycoca6 2>/dev/null || true

# restore the Claude Code settings the installer backed up
mv ~/.claude/settings.json.bak-voice ~/.claude/settings.json

voicemode off
```

The container, the models and the repo are separate:

```bash
./scripts/dbox.sh rm          # the container
rm -rf ~/.ollama              # the models — tens of gigabytes
```

Back up `.voice/agents/memory/` before deleting the repo. It is the one piece of
state that cannot be rebuilt.
