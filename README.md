# Ignis

A local voice assistant that drives coding agents. You talk, it listens, it
answers in a fine-tuned voice, and it can put Claude Code or OpenCode to work on
your repositories while you keep your hands on the keyboard.

Everything in the voice path runs on your own machine and your own GPU:
synthesis, transcription, the wake word, command routing, reply summarization,
and long-term memory. The only thing that leaves the box is the coding agent's
own inference, plus one cloud model kept as a fallback for when the local one is
busy or unreachable.

```
        "Ignis, have claude fix the failing tests in the api repo"
                              |
   mic ──► VAD ──► local STT ──► clarify ──► route ──► dispatch ──► claude -p
                                                                      |
   speakers ◄── SNAC ◄── fine-tuned TTS ◄── summarize ◄── reply ◄──────┘
```

---

## What it does

| | |
|---|---|
| **Speaks** | A LoRA fine-tuned Orpheus 3B model generates audio tokens; a SNAC codec decodes them to 24 kHz audio. Runs on an AMD GPU through Ollama and ROCm. |
| **Listens** | Always-on wake word with voice-activity detection, or a global hotkey, or push-to-talk. Local speech-to-text, with echo cancellation so you can talk over it and it stops. |
| **Understands** | Freely-phrased commands are repaired against context, then routed to intents by a local 30B model. If something essential is missing it asks one clarifying question rather than guessing. |
| **Works** | Dispatches background jobs to Claude Code or OpenCode, relays follow-ups into already-running sessions, reports what a job changed, and can undo it. |
| **Remembers** | Three memory tiers with a nightly consolidation pass and embedding-based recall. |
| **Types** | The dictation hotkey transcribes and types straight into whatever window has focus. |

Ask it for a status report, tell it to start a task in a named project, ask what
a task changed, tell it to undo that, set a reminder, or just talk to it.

---

## Requirements

This is built for one fairly specific machine. Read this before you start.

| | |
|---|---|
| **GPU** | AMD, ROCm-capable, 16 GB VRAM or more. Developed on an RX 9070 XT (RDNA4, gfx1201) with ROCm 7.2.3. A different card may need `num_gpu` retuned; see [configuration](docs/configuration.md). |
| **OS** | Linux with systemd user services, PipeWire, and podman + distrobox. Developed on Fedora-family. |
| **Desktop** | KDE Plasma for the global hotkeys — they use a KDE-only mechanism. Everything else works anywhere; see [installation](docs/installation.md#hotkeys-on-non-kde-desktops) for equivalents. |
| **Disk** | Roughly 60 GB: a 30B summarizer, the voice models, ROCm, and the container. |
| **Mic** | Any PipeWire capture source. |
| **Accounts** | Claude Code and/or OpenCode, authenticated. |

**NVIDIA is not supported.** The GPU path is ROCm throughout — the container
passes `/dev/kfd`, Ollama uses the ROCm runtime, and PyTorch comes from the ROCm
wheels. Porting is possible but is not a configuration change.

**The fine-tuned voice weights are not in this repository.** They are gigabytes
of GGUF, they are gitignored, and the Ignis voice specifically was trained on
audio from a commercial game, so it is not redistributable. You will either
restore your own backup or train a voice from your own corpus — see
[training](docs/training.md). Everything else in the stack works without it; you
just get no Ignis voice.

---

## Install

```bash
git clone https://github.com/menonakhilmenon/tts-amd.git
cd tts-amd
./install.sh --dry-run     # see exactly what it will do
./install.sh
```

The installer is staged and idempotent — re-running it is the supported way to
repair a partial install.

```
preflight   check host tools, GPU, audio, permissions, disk
relocate    rewrite the repo path baked into the tree
container   create the distrobox with GPU passthrough
rocm        ROCm and ROCm PyTorch inside it
venv        the Python environment every script expects
ollama      install Ollama, pull the models, register the voice
opencode    the tool-less agent the pipeline needs
services    hooks, plugin, systemd units, hotkeys
validate    end-to-end checks
```

Run one stage with `--stage <name>`, resume with `--from <name>`, skip with
`--skip <name>`. Full walkthrough, including everything the installer touches
outside the repo: **[docs/installation.md](docs/installation.md)**.

> The repo path is written into ~65 files as a literal. The `relocate` stage
> rewrites it to wherever you cloned, which is why the clone location does not
> have to match the author's. It shows up as a large diff; that is expected.

Then:

```bash
./speak --ignis "Reporting for duty."     # hear the voice
./ignis --once "status report"            # test the controller
voicemode status                          # the installer already turned this on
```

and say "Ignis, status report" out loud.

---

## Documentation

| | |
|---|---|
| [Installation](docs/installation.md) | Prerequisites, what each stage does, everything installed outside the repo, and manual installation |
| [Architecture](docs/architecture.md) | How the pieces fit, what runs where, and the design rules that are load-bearing |
| [CLI reference](docs/cli-reference.md) | Every command in the repo root |
| [Scripts reference](docs/scripts-reference.md) | Everything under `scripts/` |
| [Configuration](docs/configuration.md) | Every environment variable and config file, plus tuning recipes |
| [Troubleshooting](docs/troubleshooting.md) | Organized by symptom |
| [Training a voice](docs/training.md) | Building the voice model from a corpus |
| [AGENTS.md](AGENTS.md) | Working notes and the full gotcha ledger, aimed at coding agents |
| [REPRODUCE.md](REPRODUCE.md) | Disaster recovery — what is not in git and how to restore it |

---

## Layout

```
speak, listen, transcribe, voice, ignis, agentspeak, voicemode, ...
                       the user-facing commands
orpheus/               TTS and STT engines, the training pipeline
scripts/               helpers, installers, validation, evaluation tools
opencode-plugin/       the OpenCode integration
requirements/          Python dependency manifests
docs/                  this documentation
.venv/                 the Python environment every script expects
.voice/                runtime state, logs, memory (gitignored)
```

---

## A note on what this is

This started as one person's setup and still shows it. The install is opinionated,
the hardware assumptions are narrow, and some paths were chosen because they
worked on one machine. The documentation tries to be honest about which parts are
essential and which are incidental, and the [troubleshooting
guide](docs/troubleshooting.md) records the failures that were expensive to
diagnose so they are cheap for you.

If you are adapting it — a different GPU vendor, a different desktop, your own
voice — [architecture](docs/architecture.md) is the place to start.

---

## Built on

| | |
|---|---|
| [Orpheus TTS](https://huggingface.co/canopylabs/orpheus-3b-0.1-ft) | The TTS backbone that gets fine-tuned |
| [SNAC](https://huggingface.co/hubertsiuzdak/snac_24khz) | 24 kHz neural audio codec |
| [faster-whisper](https://github.com/SYSTRAN/faster-whisper) | Default speech recognition, and the Silero VAD |
| [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx) | Optional Parakeet recognition engine |
| [Ollama](https://ollama.com) | Serves the voice and language models |
| [Qwen3-30B-A3B](https://huggingface.co/Qwen/Qwen3-30B-A3B-Instruct-2507) | The local model that routes commands and writes the spoken replies |
| [distrobox](https://distrobox.it) | The ROCm container |

Each is under its own license; check them before redistributing anything built
from this.
