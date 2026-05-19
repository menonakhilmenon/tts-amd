#!/usr/bin/env python3
"""Re-validate trimmed v7_2 clips with Whisper ASR after prefix trimming."""

import os
import sys
import csv
import shutil
import argparse
import re
import wave
import struct

import numpy as np

INPUT_DIR = "/var/mnt/hdd/tts-amd/orpheus/training_data_v7_2/synthetic_trimmed"
METADATA_PATH = "/var/mnt/hdd/tts-amd/orpheus/training_data_v7_2/synthetic_emotion_metadata.csv"
OUTPUT_DIR = "/var/mnt/hdd/tts-amd/orpheus/training_data_v7_2/final_clean"
OUTPUT_CSV = "/var/mnt/hdd/tts-amd/orpheus/training_data_v7_2/final_clean/metadata.csv"
VALIDATION_CSV = "/var/mnt/hdd/tts-amd/orpheus/training_data_v7_2/validate_trimmed_results.csv"

BLOCKED_WORDS = ["ignis", "ignus", "ifnis", "ignes", "ifyness", "igneous", "ineos", "ingenious"]
MIN_DURATION = 0.3
MAX_DURATION = 30.0
MIN_ENERGY = 0.001

EMOTION_TAG_RE = re.compile(r"<(?:laugh|chuckle|sigh|cough|sniffle|groan|yawn|gasp)>")

HALLUCINATIONS = {
    "thank you.",
    "thanks for watching!",
    "bye.",
    "goodbye.",
    "see you next time.",
    "thanks for watching.",
    "subscribe.",
    "like and subscribe.",
    "please subscribe.",
    "thank you for watching.",
    "thanks for watching",
    "thank you",
    "thanks",
    "bye",
    "goodbye",
}


def is_garbled(text):
    if len(text) < 3:
        return True
    if text in HALLUCINATIONS:
        return True
    if text in ("...", "..", ".", "-", "--", "(music)", "(applause)", "(laughs)"):
        return True
    if all(c in ".-_,;:!? " for c in text):
        return True
    if not any(c.isalnum() for c in text):
        return True
    return False


def strip_emotion_tags(text):
    return EMOTION_TAG_RE.sub("", text).strip()


def text_similarity(a, b):
    a_words = set(a.lower().split())
    b_words = set(b.lower().split())
    if not a_words or not b_words:
        return 0.0
    intersection = a_words & b_words
    union = a_words | b_words
    return len(intersection) / len(union)


def get_duration(wav_path):
    with wave.open(wav_path, "rb") as wf:
        frames = wf.getnframes()
        rate = wf.getframerate()
        return frames / float(rate)


def get_energy(wav_path):
    with wave.open(wav_path, "rb") as wf:
        frames = wf.getnframes()
        n_channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        raw = wf.readframes(frames)

    if sampwidth == 2:
        fmt = f"<{len(raw) // 2}h"
        samples = np.array(struct.unpack(fmt, raw), dtype=np.float64)
    elif sampwidth == 4:
        fmt = f"<{len(raw) // 4}i"
        samples = np.array(struct.unpack(fmt, raw), dtype=np.float64)
    else:
        return 0.0

    samples = samples / (2 ** (8 * sampwidth - 1))
    if n_channels > 1:
        samples = samples[::n_channels]

    return np.sqrt(np.mean(samples ** 2))


def check_ignis_variants(text):
    lower = text.lower()
    for word in BLOCKED_WORDS:
        if word in lower:
            return word
    return None


def main():
    parser = argparse.ArgumentParser(description="Re-validate trimmed v7_2 clips with Whisper ASR")
    parser.add_argument("--model", default="medium", help="Whisper model size (default: medium)")
    parser.add_argument("--start-from", type=int, default=0, help="Resume from file index N")
    args = parser.parse_args()

    import whisper

    print(f"Loading Whisper '{args.model}' model...")
    model = whisper.load_model(args.model)
    device_name = next(model.parameters()).device
    print(f"Model loaded on: {device_name}")

    with open(METADATA_PATH, "r") as f:
        reader = csv.DictReader(f)
        metadata = {row["filename"]: row["text"] for row in reader}

    wav_files = sorted(f for f in os.listdir(INPUT_DIR) if f.endswith(".wav"))
    print(f"Found {len(wav_files)} trimmed wav files")

    if args.start_from > 0:
        wav_files = wav_files[args.start_from:]
        print(f"Resuming from index {args.start_from}, {len(wav_files)} files remaining")

    os.makedirs(OUTPUT_DIR, exist_ok=True)

    results = []
    passing = []
    counts = {
        "ok": 0,
        "leak": 0,
        "empty": 0,
        "short": 0,
        "long": 0,
        "silent": 0,
        "low_sim": 0,
    }

    for idx, wav_name in enumerate(wav_files):
        wav_path = os.path.join(INPUT_DIR, wav_name)
        original_text = metadata.get(wav_name, "")
        text_for_compare = strip_emotion_tags(original_text)

        duration = get_duration(wav_path)
        if duration < MIN_DURATION:
            results.append((wav_name, original_text, "", "short", f"duration={duration:.2f}s"))
            counts["short"] += 1
            continue
        if duration > MAX_DURATION:
            results.append((wav_name, original_text, "", "long", f"duration={duration:.2f}s"))
            counts["long"] += 1
            continue

        energy = get_energy(wav_path)
        if energy < MIN_ENERGY:
            results.append((wav_name, original_text, "", "silent", f"energy={energy:.6f}"))
            counts["silent"] += 1
            continue

        try:
            result = model.transcribe(wav_path, fp16=True)
            whisper_text = result["text"].strip()
        except Exception as e:
            print(f"  Error transcribing {wav_name}: {e}")
            results.append((wav_name, original_text, "", "empty", "transcription_error"))
            counts["empty"] += 1
            continue

        ignis_match = check_ignis_variants(whisper_text)
        garbled = is_garbled(whisper_text)

        if ignis_match:
            results.append((wav_name, original_text, whisper_text, "leak", f"ignis_variant={ignis_match}"))
            counts["leak"] += 1
            continue

        if garbled or not whisper_text:
            results.append((wav_name, original_text, whisper_text, "empty", "garbled_or_empty"))
            counts["empty"] += 1
            continue

        status = "ok"
        reason = ""

        sim = text_similarity(whisper_text, text_for_compare)
        if sim < 0.3 and len(text_for_compare.split()) > 2:
            status = "low_sim"
            reason = f"low_sim={sim:.2f}"

        results.append((wav_name, original_text, whisper_text, status, reason))
        counts[status] += 1

        if status == "ok":
            shutil.copy2(wav_path, os.path.join(OUTPUT_DIR, wav_name))
            passing.append((wav_name, original_text, "v7_2_emotion"))

        total_done = args.start_from + idx + 1
        if total_done % 25 == 0 or idx == len(wav_files) - 1:
            print(f"  [{total_done}/{len(wav_files) + args.start_from}] passed={counts['ok']} rejected={sum(counts.values()) - counts['ok']} | {wav_name}: {status} -> {whisper_text[:60]}")

    with open(VALIDATION_CSV, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["filename", "text_original", "text_asr", "status", "reason"])
        for item in results:
            writer.writerow(item)

    with open(OUTPUT_CSV, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["filename", "text", "source"])
        for item in passing:
            writer.writerow(item)

    print("\n" + "=" * 60)
    print("TRIMMED CLIP RE-VALIDATION SUMMARY")
    print("=" * 60)
    total = len(results)
    print(f"Total processed:     {total}")
    print(f"  Passed (OK):      {counts['ok']}")
    print(f"  Ignis leak:       {counts['leak']}")
    print(f"  Empty/garbled:    {counts['empty']}")
    print(f"  Too short:        {counts['short']}")
    print(f"  Too long:         {counts['long']}")
    print(f"  Silent/low energy:{counts['silent']}")
    print(f"  Low similarity:   {counts['low_sim']}")
    print(f"Pass rate:           {counts['ok']}/{total} ({100*counts['ok']/total:.1f}%)")
    print(f"Clean clips copied to: {OUTPUT_DIR}")
    print(f"Validation results:    {VALIDATION_CSV}")
    print(f"Final metadata:        {OUTPUT_CSV}")

    if counts["leak"] > 0:
        print(f"\n--- Clips with ignis variant STILL present after trimming ---")
        for item in results:
            if item[3] == "leak":
                print(f"  {item[0]}: original='{item[1]}' asr='{item[2]}' reason='{item[4]}'")

    if counts["empty"] > 0:
        print(f"\n--- Empty/garbled transcriptions ---")
        for item in results:
            if item[3] == "empty":
                print(f"  {item[0]}: asr='{item[2]}' reason='{item[4]}'")

    if counts["low_sim"] > 0:
        print(f"\n--- Low similarity clips ---")
        for item in results:
            if item[3] == "low_sim":
                print(f"  {item[0]}: original='{item[1]}' asr='{item[2]}' reason='{item[4]}'")


if __name__ == "__main__":
    main()
