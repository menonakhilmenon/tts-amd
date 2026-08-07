# Reproducing the Ignis Voice Stack from a Fresh Clone

> **Start with [`docs/installation.md`](docs/installation.md) instead.** A fresh
> clone is installed with `./install.sh`, which does everything below in the
> right order, checks prerequisites first, and rewrites the hardcoded repo path
> so the clone location no longer has to match.
>
> This file remains the **disaster-recovery** reference: §1 lists what is not in
> git and must be backed up, and §8 covers rebuilding the voice weights. The
> rest is kept as the manual, step-by-step account of the same install.

Everything needed to rebuild the complete project — Orpheus TTS with the
Ignis fine-tuned voice, local STT, the browser front-end, the Ignis
master controller, and all coding-agent integrations — on a fresh
machine, starting from `git clone`.

> The always-on desktop wake-word loop (`ignis-handsfree.service`) was
> **retired 2026-08-07**, superseded by the browser front-end. Its code
> and `scripts/install-handsfree.sh` are still in the tree for a manual
> rollback, and this document still records its steps as that rollback
> path — but `install.sh` no longer installs it, and a fresh machine
> should not need it.

Read §1 first: two classes of things are **not in git** and are gone
forever if the original machine dies without a backup.

---

## 1. What git does NOT give you (back these up!)

| Artifact | Where it lives | If lost |
|---|---|---|
| **Fine-tuned voice weights** `orpheus/ignis-orpheus-{Q4_K_M,F16}-v11.gguf` (and `-v7_2`, the synthetic-generation base) | main checkout `orpheus/` (gitignored `*.gguf`; ~2.1 GB Q4, ~6.6 GB F16) | Retrain from FFXV game files (§8) — hours of work, needs the game |
| **Ignis's memory** (`long-term.json`, `archive/facts.jsonl`, dream reports) | `.voice/agents/memory/` (gitignored) | Ignis forgets everything he learned; no rebuild possible |
| Canned hands-free acks (`ack-wake.wav`, `ack-dismiss.wav`) | `.voice/handsfree/` | Regenerate: `speak.py --text "Sir?" --output ...` (needs TTS working) |
| Provider credentials for the cloud fallback (zai / glm-5.1) | `~/.config/opencode/` auth state | Re-authenticate opencode with your provider |
| `~/.config/opencode/opencode.jsonc` with the `oneshot` agent | host home dir | Recreate from §6.3 (contents documented there) |

Minimal backup set for a full restore:
`orpheus/*.gguf`, `.voice/agents/memory/`, `.voice/handsfree/`, `~/.config/opencode/`.

---

## 2. Hardware & host OS assumptions

- **GPU**: AMD Radeon RX 9070 XT (RDNA4 / gfx1201, 16 GB VRAM). ROCm
  7.2.3 supports it natively — **no** `HSA_OVERRIDE_GFX_VERSION` (scripts
  actively unset it before starting Ollama). A different AMD card means
  revisiting `num_gpu=24` (§6.2) and possibly the override var.
- **Host OS**: Fedora-family with KDE Plasma (hotkeys use
  `kbuildsycoca6`/X-KDE-Shortcuts), PipeWire audio, systemd user
  services, podman + distrobox.
- **Host CLIs needed**: `distrobox`, `podman`, `jq`, `curl`, `openssl`,
  `ffmpeg`, `uv`, `ydotool`, `claude` (Claude Code), `opencode`,
  optionally `kdeconnect-cli`.
- **Mic**: any PipeWire capture source. (The original Blue mic 046d:0ab7
  has a firmware wedge at every boot — `scripts/fix-blue-mic.sh`
  documents it; fix is BIOS ErP + Fast-Boot-USB-skip, stopgap is
  replugging the cable at the mic end.)
- **Filesystem warning**: the original disk is **ntfs3**, whose truncate
  path can wedge inodes in unkillable D-state under concurrency
  (2026-07-17 incident, see AGENTS.md). Use ext4/btrfs if you can. If
  stuck on ntfs3: never open files with O_TRUNC from concurrent
  processes — append instead.

**Ports used**: 8000 (Ollama — *not* the default 11434), 4096 (opencode
server).

---

## 3. Clone — the path is load-bearing

Every script hardcodes `REPO_DIR=/var/mnt/hdd/tts-amd`; the literal appears
in ~65 tracked files, including `orpheus/Modelfile.ignis`, `distrobox.ini`
and the systemd unit templates inside the installers.

`./install.sh --stage relocate` rewrites it to wherever you cloned, so you
no longer have to match this path. Do that instead of the manual sed. The
rest of this section describes the original fixed-path layout.

```bash
sudo mkdir -p /var/mnt/hdd && sudo chown $USER /var/mnt/hdd
git clone <remote> /var/mnt/hdd/tts-amd
cd /var/mnt/hdd/tts-amd               # no submodules — a plain clone is complete
```

Now restore the backed-up artifacts from §1: the `*.gguf` files into
`orpheus/`, and (if migrating, not rebuilding) `.voice/agents/memory/`
and `.voice/handsfree/` into place. `.voice/` structure is otherwise
created on demand by the scripts — no manual mkdirs needed.

---

## 4. Container + GPU runtime

```bash
./scripts/dbox.sh create             # ubuntu:22.04 distrobox "tts-amd",
                                     # bind-mounts the repo, passes /dev/kfd + /dev/dri,
                                     # runs scripts/init-container.sh (apt: python3, venv,
                                     # portaudio19-dev, pulseaudio-utils, ffmpeg, ...)
./scripts/install-rocm.sh            # ROCm 7.2.3 inside the container
```

### Python venv (inside the container)

The venv lives at the repo root, `.venv`, and is referenced by that path
everywhere. (It used to sit one level down, inside a vendored submodule;
older notes and backups may still show it there.)

```bash
./scripts/dbox.sh enter
cd /var/mnt/hdd/tts-amd
uv venv --python 3.12                            # pin the interpreter — the
                                                 # container's system python is
                                                 # 3.10 and this stack wants 3.12
.venv/bin/python -m pip install -r requirements/runtime.txt
./scripts/ollama.sh fix-torch                    # replace CUDA torch with
                                                 # torch==2.12.0+rocm7.2 wheels
```

`fix-torch` exists because installing `snac` drags in the CUDA torch build
from PyPI — rerun it any time the venv is rebuilt. SNAC weights (`hubertsiuzdak/snac_24khz`) and
the faster-whisper `small` model download themselves on first use.

---

## 5. Ollama + models

```bash
./scripts/ollama.sh install          # Ollama v0.24.0 + ROCm runtime into
                                     # ~/.local/bin + ~/.local/lib/ollama
./scripts/ollama.sh start            # serves on PORT 8000, OLLAMA_KEEP_ALIVE=24h
```

Pull/create every model (note `OLLAMA_HOST` — port 8000):

```bash
export OLLAMA_HOST=localhost:8000
ollama pull llama3.2:3b                                          # small fallback
ollama pull hf.co/unsloth/Qwen3-30B-A3B-Instruct-2507-GGUF:Q4_K_M  # the "smart" brain (~18 GB)
ollama pull nomic-embed-text                                     # memory embeddings
cd orpheus && ollama create ignis-orpheus -f Modelfile.ignis     # needs the v11 gguf from §1
```

**Do not skip** `ignis-orpheus` — it is the voice. The Modelfile points
at `orpheus/ignis-orpheus-Q4_K_M-v11.gguf` by absolute path.

Smoke test: `./speak --ignis "Reporting for duty."` should speak in
Ignis's voice (Ollama token generation → SNAC decode → paplay).

---

## 6. Host integrations

### 6.1 Voice installers (run in this order)

```bash
./scripts/install-voice.sh            # ~/.claude/settings.json hooks (Stop is SYNCHRONOUS —
                                      #   load-bearing for the session relay), opencode
                                      #   plugin symlink, ydotoold service, KDE hotkeys
                                      #   Meta+Alt+V (listen) / Meta+Alt+I (ignis),
                                      #   ~/.config/voicemode/projects seed, voicemode on
./scripts/install-opencode-service.sh # opencode-server.service (port 4096) + health timer
./scripts/install-voicestack-service.sh # ignis-voicestack.service: ollama at boot
./scripts/install-web-service.sh      # ignis-web.service (browser front-end on
                                      #   127.0.0.1:8787; ordered after voicestack)
#./scripts/install-handsfree.sh       # ROLLBACK ONLY — the retired wake-word + VAD
                                      #   loop. Not part of a fresh install.
./scripts/install-dream-timer.sh      # ignis-dream.timer (03:30 nightly memory consolidation)
./scripts/install-bench-timer.sh      # ignis-bench.timer (hourly latency tripwire; install
                                      #   LAST — it exercises everything above)
```

Claude Code sessions started *before* `install-voice.sh` keep their old
hook snapshot — restart them.

### 6.2 Gotchas that cost real debugging time (all verified the hard way)

- **`opencode-server.service` `WorkingDirectory=` must be the repo.**
  opencode is project-scoped; served from `$HOME` it silently returns
  EMPTY turns for every request with zero errors anywhere.
- **`num_ctx` must be 8192 at every Ollama call site** — any mismatch
  makes Ollama reload the 30B model on each call (seconds → minutes).
- **`num_gpu=24`** keeps Qwen3-30B resident *beside* the Orpheus TTS
  model on the 16 GB card (~53 tok/s). 26 fit originally but stopped
  once desktop+SNAC overhead grew (2026-07-17) — the models then evict
  each other on every clarify↔speak alternation. After a speak,
  `ollama ps` must show BOTH models and a second call's
  `load_duration` must be ~0; if not, lower `num_gpu` further.
- **PipeWire capture needs a numeric node-id target** (`listen` resolves
  it via wpctl). Default-target/by-name capture records silence. Sink
  monitors only work through the pulse layer (`parecord`).
- **Anything spawned from a hook or short-lived caller needs
  `setsid -f`**, not `nohup &` — process-group teardown kills it.
- **The user-facing prose ban on the 3B model stands**: llama3.2:3b
  invents events and inverts meanings; it may route intents, never
  compose speech. Qwen3-30B (not a 3B) is the composition floor.

### 6.3 `~/.config/opencode/opencode.jsonc` (create by hand)

Every internal LLM call (`scripts/llm.sh`) runs `opencode run --agent
oneshot`. Without this tool-less agent the default agent sometimes goes
agentic on task-shaped prompts (it once ran `./speak` itself,
server-side). Minimal required content:

```jsonc
{
  "agent": {
    "oneshot": {
      "description": "Tool-less one-shot answers for the voice pipeline",
      "tools": { "*": false }
    }
  }
}
```

Also authenticate opencode with your cloud provider; the pipeline's
cloud fallback model is `zai-coding-plan/glm-5.1`
(`IGNIS_CLARIFY_MODEL` / `IGNIS_DREAM_MODEL`).

### 6.4 Optional: phone notifications

```bash
echo "ignis-$(openssl rand -hex 8)" > ~/.config/voicemode/ntfy-topic
# subscribe to that topic in the ntfy phone app; or pair KDE Connect —
# scripts/notify-phone.sh tries KDE Connect first, then ntfy, else no-op.
```

---

## 7. Validation

```bash
./transcribe .voice/stt-test.wav      # STT round-trip (first call starts the daemon)
./scripts/validate-voice.sh           # end-to-end voice flows
./scripts/validate-ignis.sh           # controller intents (28 checks)
./scripts/bench-voice.sh              # stage latencies; healthy reference (2026-07-17):
                                      #   STT 0.6s · clarify ~1.4s · route 1.1s · ack 0.6s
                                      #   status e2e ~2-3.5s · chat e2e ~4s · recall 0.02s
                                      #   TTS first-chunk 0.8s (resident) · cloud ref ~4s
systemctl --user status opencode-server ignis-web ydotoold
```

Then open `http://127.0.0.1:8787/`, click Connect, and say "Ignis,
status report" out loud.

**Boot note**: `ignis-voicestack.service` (installed above) brings
ollama up at login with retries, and `ignis-web` orders itself
after it — reboots need no manual steps. **Warm reboots wedge the Blue
mic** (no power cut; see §2) — replug the cable at the mic end. The
browser reports a dead mic itself; the retired hands-free loop used to
log "mic delivers NO frames" and push a phone alert.

---

## 8. Rebuilding the voice from scratch (if the GGUFs are lost)

The v11 voice (A/B winner 35/40 vs v7_2's 31/40) was trained on 1,609
Ignis clips extracted from Final Fantasy XV game files. Requirements:
an FFXV install (the English `.earc` audio banks), `vgmstream-cli`, and
the in-repo pipeline:

```bash
# inside the container, GPU required
orpheus/earc_extract.py + orpheus/extract_v11_audio.py   # unpack game audio
                       # (expects banks under orpheus/training_data_v11/raw_banks)
orpheus/classify_speakers_v11.py + rescore_speakers_v11.py  # find Ignis's lines
orpheus/build_v11_dataset.py + merge_v11.py              # SNAC-encode dataset
./scripts/run-v11-pipeline.sh                            # LoRA fine-tune + merge
# then quantize to Q4_K_M and: ollama create ignis-orpheus -f orpheus/Modelfile.ignis
```

Ground rules learned across v8-v11: **never train on model-generated
synthetic audio** (v8's downfall); train on game-file clips only; and
any new voice must beat the incumbent in a blind A/B (v11's bar: 35/40)
before deployment.

---

## 9. What runs where (orientation map)

| Piece | Runs | Started by |
|---|---|---|
| Ollama (ignis-orpheus + Qwen3-30B + embeddings), port 8000 | **host** (`~/.local/bin/ollama serve`, not the container) | `./scripts/ollama.sh start` (or `ignis-voicestack.service` at login) |
| SNAC decode daemon (`orpheus/.snac.sock`) | container | lazily by `_speak_raw` |
| STT daemon (`orpheus/.stt.sock`, faster-whisper small, CPU int8) | container | lazily by `./transcribe` (flock-serialized) |
| opencode server, port 4096 | host, systemd user | `opencode-server.service` (auto) |
| Browser front-end, port 8787 | host, systemd user | `ignis-web.service` (auto) |
| Hands-free wake loop | host, systemd user | `ignis-handsfree.service` — **retired 2026-08-07**, rollback only |
| Nightly memory dream, 03:30 | host, systemd user | `ignis-dream.timer` (auto) |
| Claude Code hooks → speech/registry/relay | host | `~/.claude/settings.json` (installed once) |
| OpenCode plugin → speech/registry | host | `~/.config/opencode/plugin/voice.js` symlink |

For architecture details, per-feature behavior, and the full gotcha
ledger, read `AGENTS.md` — this file only covers getting from zero to
running.
