#!/usr/bin/env bash
# Barge-in: silence Ignis NOW and flush everything he was going to say.
#
# 1. Bumps .voice/speak-epoch — speakers queued on the speech lock (and
#    in-flight ack/murmur/reply composition in ignis-ctl) compare their
#    enqueue-time epoch and discard themselves instead of speaking.
# 2. Kills the active utterance: paplay (immediate silence) and its
#    speak.py --text driver so the rest of the sentence never resumes.
#    The pattern must never match the SNAC daemon ("speak.py serve").
#
# Called by: listen (on every recording start — pressing the talk key means
# "I'm talking now"), and ignis's silence intent ("be quiet").
REPO_DIR="/var/mnt/hdd/tts-amd"
VOICE_DIR="${REPO_DIR}/.voice"
mkdir -p "$VOICE_DIR"

date +%s%N > "${VOICE_DIR}/speak-epoch"
pkill -f "speak\.py --text" 2>/dev/null
# -x: match the process NAME exactly — a full-cmdline match ("-f paplay")
# once killed an innocent shell whose command line merely mentioned paplay.
pkill -x paplay 2>/dev/null
exit 0
