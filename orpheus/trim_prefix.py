#!/usr/bin/env python3
"""Trim ignis prefix from synthetic TTS clips using Whisper transcription with word timestamps."""

import argparse
import csv
import os
import shutil
import wave

import numpy as np
import whisper

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
INPUT_DIR = os.path.join(SCRIPT_DIR, "training_data_v3", "synthetic")
METADATA_CSV = os.path.join(SCRIPT_DIR, "training_data_v3", "synthetic_metadata.csv")
OUTPUT_DIR = os.path.join(SCRIPT_DIR, "training_data_v3", "synthetic_trimmed")
OUTPUT_CSV = os.path.join(SCRIPT_DIR, "training_data_v3", "synthetic_trimmed_metadata.csv")

BUFFER_MS = 50
SAMPLE_RATE = 24000

IGNIS_VARIANTS = {
    "ignis", "isnis", "isness", "asian", "agents", "vision", "in yes", "inus",
    "easiness", "isner", "igenous", "igini", "ifness", "agness", "isma",
    "bidness", "izhen", "izhun", "enjj", "ejn", "ines", "ineos", "engines",
    "isn't", "isn't it", "iness", "isom", "issan", "islet", "ixnis",
    "ignes", "ignas", "ignus", "igdis", "ignor", "ignore", "igniting",
    "ignition", "igloo", "isness", "easiness", "business",
}


def edit_distance(a, b):
    if len(a) < len(b):
        return edit_distance(b, a)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for ca in a:
        curr = [prev[0] + 1]
        for j, cb in enumerate(b):
            curr.append(min(prev[j + 1] + 1, curr[j] + 1, prev[j] + (ca != cb)))
        prev = curr
    return prev[-1]


def is_ignis_variant(word):
    w = word.strip().lower().strip(".,!?;:'\"")
    if w in IGNIS_VARIANTS:
        return True
    if edit_distance(w, "ignis") <= 3:
        return True
    return False


def find_real_text_start(whisper_words, intended_text):
    """Find where the intended text starts in Whisper's word list.

    Two-pass approach:
      Pass 1: Skip consecutive ignis variant words from the start.
      Pass 2: Verify the remaining words roughly match the intended text.

    Returns (trim_point_seconds, prefix_words) or (None, []) if no prefix detected.
    """
    intended_words = intended_text.strip().lower().split()
    if not intended_words:
        return None, []

    first_intended = intended_words[0].strip(".,!?;:'\"")

    prefix_end = 0
    for i, w in enumerate(whisper_words):
        w_text = w["word"].strip().lower().strip(".,!?;:'\"")
        if is_ignis_variant(w_text):
            prefix_end = i + 1
        else:
            break

    if prefix_end == 0:
        return None, []

    if is_ignis_variant(first_intended):
        intended_ignis_count = 0
        for iw in intended_words:
            if is_ignis_variant(iw.strip(".,!?;:'\"")):
                intended_ignis_count += 1
            else:
                break
        if prefix_end <= intended_ignis_count:
            return None, []

    remaining = whisper_words[prefix_end:]
    if not remaining:
        return None, []

    def word_matches(w_clean, target):
        if len(target) <= 2:
            return w_clean == target
        return (w_clean == target or
                w_clean.startswith(target[:4]) or
                target.startswith(w_clean[:4]))

    for offset in range(min(3, len(remaining))):
        w_text = remaining[offset]["word"].strip().lower().strip(".,!?;:'\"")
        if word_matches(w_text, first_intended):
            actual_end = prefix_end + offset
            prefix_words = [whisper_words[j]["word"] for j in range(actual_end)]
            return whisper_words[actual_end]["start"], prefix_words

    return None, []


def trim_wav(input_path, output_path, start_seconds, buffer_ms=BUFFER_MS):
    with wave.open(input_path, "rb") as wf:
        sr = wf.getframerate()
        n_frames = wf.getnframes()
        audio = wf.readframes(n_frames)
    audio_np = np.frombuffer(audio, dtype=np.int16)
    buffer_samples = int(sr * buffer_ms / 1000)
    start_sample = max(0, int(start_seconds * sr) - buffer_samples)
    trimmed = audio_np[start_sample:]
    with wave.open(output_path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(trimmed.tobytes())


def main():
    parser = argparse.ArgumentParser(description="Trim ignis prefix from synthetic TTS clips")
    parser.add_argument("--device", default="cuda", help="Device for Whisper model (default: cuda)")
    parser.add_argument("--whisper-model", default="medium.en", help="Whisper model size (medium.en recommended)")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be done without writing files")
    args = parser.parse_args()

    print(f"Loading Whisper '{args.whisper_model}' on {args.device}...")
    model = whisper.load_model(args.whisper_model, device=args.device)
    print("Model loaded.")

    if not os.path.exists(METADATA_CSV):
        print(f"ERROR: Metadata not found: {METADATA_CSV}")

    with open(METADATA_CSV, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    rows = [r for r in rows if r.get("status") == "ok"]
    print(f"Found {len(rows)} clips with status=ok in metadata")

    os.makedirs(OUTPUT_DIR, exist_ok=True)
    stats = {"trimmed": [], "no_prefix": [], "no_match": [], "error": []}

    for idx, row in enumerate(rows):
        fname = row["filename"]
        intended = row["text"]
        wav = os.path.join(INPUT_DIR, fname)

        if not os.path.exists(wav):
            stats["error"].append((fname, intended, "file not found"))
            continue

        try:
            result = model.transcribe(wav, language="en", word_timestamps=True)
            all_words = []
            for seg in result["segments"]:
                all_words.extend(seg.get("words", []))

            if not all_words:
                stats["error"].append((fname, intended, "no words detected"))
                continue

            trim_point, prefix_words = find_real_text_start(all_words, intended)

            if trim_point is not None and trim_point > 0.03:
                with wave.open(wav, "rb") as wf:
                    dur = wf.getnframes() / wf.getframerate()
                removed_ms = int(trim_point * 1000)

                if not args.dry_run:
                    trim_wav(wav, os.path.join(OUTPUT_DIR, fname), trim_point)
                stats["trimmed"].append((fname, intended, " ".join(prefix_words), f"{removed_ms}ms/{int(dur * 1000)}ms"))
            else:
                if not args.dry_run:
                    shutil.copy2(wav, os.path.join(OUTPUT_DIR, fname))
                stats["no_prefix"].append((fname, intended, all_words[0]["word"]))
        except Exception as e:
            stats["error"].append((fname, intended, str(e)[:120]))

        if (idx + 1) % 25 == 0:
            t = len(stats["trimmed"])
            n = len(stats["no_prefix"])
            e = len(stats["error"])
            print(f"  [{idx + 1}/{len(rows)}] trimmed={t} no_prefix={n} errors={e}")

    with open(OUTPUT_CSV, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["filename", "text", "status", "detail"])
        for cat in ["trimmed", "no_prefix", "no_match", "error"]:
            for item in stats[cat]:
                w.writerow([item[0], item[1], cat, item[2] if len(item) > 2 else ""])

    print()
    print("=" * 60)
    print("PREFIX TRIMMING SUMMARY")
    print("=" * 60)
    total = sum(len(v) for v in stats.values())
    print(f"Total:       {total}")
    print(f"  Trimmed:   {len(stats['trimmed'])}")
    print(f"  No prefix: {len(stats['no_prefix'])}")
    print(f"  No match:  {len(stats['no_match'])}")
    print(f"  Errors:    {len(stats['error'])}")
    print(f"Output dir:  {OUTPUT_DIR}")
    print(f"Metadata:    {OUTPUT_CSV}")

    if stats["trimmed"]:
        print(f"\nSample trims:")
        for fname, intended, prefix, detail in stats["trimmed"][:10]:
            print(f"  {fname}: prefix=\"{prefix}\" -> {detail}")

    if stats["error"]:
        print(f"\nErrors:")
        for item in stats["error"][:10]:
            print(f"  {item[0]}: {item[2]}")


if __name__ == "__main__":
    main()
