#!/usr/bin/env python3
"""Trim ignis prefix from v7_2 synthetic TTS clips using Whisper word timestamps."""

import argparse
import csv
import os
import shutil
import wave

import numpy as np
import whisper

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
INPUT_DIR = os.path.join(SCRIPT_DIR, "training_data_v7_2", "synthetic_clean")
FILTER_CSV = os.path.join(SCRIPT_DIR, "training_data_v7_2", "filter_results.csv")
OUTPUT_DIR = os.path.join(SCRIPT_DIR, "training_data_v7_2", "synthetic_trimmed")
OUTPUT_CSV = os.path.join(SCRIPT_DIR, "training_data_v7_2", "trim_results.csv")

BUFFER_MS = 50

IGNIS_VARIANTS = {
    "ignis", "isnis", "isness", "asian", "agents", "vision", "in yes", "inus",
    "easiness", "isner", "igenous", "igini", "ifness", "agness", "isma",
    "bidness", "izhen", "izhun", "enjj", "ejn", "ines", "ineos", "engines",
    "isn't", "isn't it", "iness", "isom", "issan", "islet", "ixnis",
    "ignes", "ignas", "ignus", "igdis", "ignor", "ignore", "igniting",
    "ignition", "igloo", "isness", "easiness", "business",
    "ignous", "inyes", "inius", "enius", "ifyiness", "inios",
    "igneous", "ifness", "innis", "innes",
    "ifyness", "enis", "enus", "ease", "in",
    "indigenous", "ennius", "aeneas", "eagerness",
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
    if not w:
        return False
    if w in IGNIS_VARIANTS:
        return True
    if len(w) <= 3:
        return False
    if len(w) >= 5 and edit_distance(w, "ignis") <= 2:
        return True
    if len(w) >= 5 and edit_distance(w, "inus") <= 2:
        return True
    if len(w) >= 6 and edit_distance(w, "igneous") <= 3:
        return True
    return False


def find_prefix_end(whisper_words):
    """Find how many leading words are ignis variants.

    Returns (num_prefix_words, prefix_words_list).
    """
    prefix_end = 0
    for i, w in enumerate(whisper_words):
        w_text = w["word"].strip().lower().strip(".,!?;:'\"")
        if is_ignis_variant(w_text):
            prefix_end = i + 1
        else:
            break
    return prefix_end, [whisper_words[j]["word"].strip() for j in range(prefix_end)]


def find_real_text_start(whisper_words, intended_text):
    """Find where the intended text starts in Whisper's word list.

    Returns (trim_point_seconds, prefix_words) or (None, []) if no prefix detected.
    """
    intended_words = intended_text.strip().lower().split()
    if not intended_words:
        return None, []

    first_intended = intended_words[0].strip(".,!?;:'\"")

    prefix_end, prefix_words = find_prefix_end(whisper_words)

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
            prefix_words = [whisper_words[j]["word"].strip() for j in range(actual_end)]
            trim_sec = whisper_words[actual_end]["start"]
            if trim_sec > 0.03:
                return trim_sec, prefix_words
            else:
                return None, []

    trim_sec = whisper_words[prefix_end]["start"]
    if trim_sec > 0.03:
        return trim_sec, prefix_words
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
    parser = argparse.ArgumentParser(description="Trim ignis prefix from v7_2 synthetic clips")
    parser.add_argument("--device", default="cuda", help="Device for Whisper (default: cuda)")
    parser.add_argument("--whisper-model", default="medium.en", help="Whisper model size")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be done without writing")
    args = parser.parse_args()

    print(f"Loading Whisper '{args.whisper_model}' on {args.device}...")
    model = whisper.load_model(args.whisper_model, device=args.device)
    print("Model loaded.")

    with open(FILTER_CSV, newline="", encoding="utf-8") as f:
        all_rows = list(csv.DictReader(f))

    rows = {r["filename"]: r for r in all_rows if r["status"] in ("ok", "weak_emotion")}
    print(f"Found {len(rows)} passed clips in filter CSV")

    wav_files = sorted(f for f in os.listdir(INPUT_DIR) if f.endswith(".wav"))
    print(f"Found {len(wav_files)} wav files in {INPUT_DIR}")

    os.makedirs(OUTPUT_DIR, exist_ok=True)
    stats = {"trimmed": [], "no_prefix": [], "no_match": [], "error": []}

    for idx, fname in enumerate(wav_files):
        row = rows.get(fname)
        if not row:
            stats["error"].append((fname, "", f"not in filter CSV"))
            continue

        intended = row["text_original"]
        wav_path = os.path.join(INPUT_DIR, fname)

        try:
            result = model.transcribe(wav_path, language="en", word_timestamps=True)
            all_words = []
            for seg in result["segments"]:
                all_words.extend(seg.get("words", []))

            if not all_words:
                stats["error"].append((fname, intended, "no words detected"))
                continue

            trim_point, prefix_words = find_real_text_start(all_words, intended)

            if trim_point is not None and trim_point > 0.03:
                with wave.open(wav_path, "rb") as wf:
                    dur = wf.getnframes() / wf.getframerate()
                removed_ms = int(trim_point * 1000)

                if not args.dry_run:
                    trim_wav(wav_path, os.path.join(OUTPUT_DIR, fname), trim_point)
                stats["trimmed"].append((
                    fname, intended,
                    " ".join(prefix_words),
                    f"{removed_ms}ms/{int(dur * 1000)}ms",
                    all_words[0].get("start", 0),
                    trim_point,
                ))
            else:
                if not args.dry_run:
                    shutil.copy2(wav_path, os.path.join(OUTPUT_DIR, fname))
                first_word_text = all_words[0]["word"].strip() if all_words else ""
                stats["no_prefix"].append((fname, intended, first_word_text))

        except Exception as e:
            stats["error"].append((fname, intended, str(e)[:200]))

        if (idx + 1) % 25 == 0:
            t = len(stats["trimmed"])
            n = len(stats["no_prefix"])
            e = len(stats["error"])
            print(f"  [{idx + 1}/{len(wav_files)}] trimmed={t} no_prefix={n} errors={e}")

    with open(OUTPUT_CSV, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["filename", "text_original", "status", "prefix_words", "detail", "first_word_start", "trim_point"])
        for cat in ["trimmed", "no_prefix", "no_match", "error"]:
            for item in stats[cat]:
                row_data = [item[0], item[1], cat]
                if cat == "trimmed":
                    row_data.extend([item[2], item[3], f"{item[4]:.3f}", f"{item[5]:.3f}"])
                elif cat == "no_prefix":
                    row_data.extend([item[2], "", "", ""])
                else:
                    row_data.extend([item[2], "", "", ""])
                w.writerow(row_data)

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
    print(f"Results CSV: {OUTPUT_CSV}")

    if stats["trimmed"]:
        trim_amounts = []
        for item in stats["trimmed"]:
            detail = item[3]
            removed_ms = int(detail.split("ms/")[0])
            trim_amounts.append(removed_ms)
        avg_ms = sum(trim_amounts) / len(trim_amounts)
        min_ms = min(trim_amounts)
        max_ms = max(trim_amounts)
        print(f"\nTrim statistics:")
        print(f"  Average trim: {avg_ms:.0f}ms")
        print(f"  Min trim:     {min_ms}ms")
        print(f"  Max trim:     {max_ms}ms")

        print(f"\nSample trims:")
        for fname, intended, prefix, detail, _, _ in stats["trimmed"][:15]:
            print(f"  {fname}: prefix=\"{prefix}\" -> {detail}")

    if stats["error"]:
        print(f"\nErrors:")
        for item in stats["error"][:10]:
            print(f"  {item[0]}: {item[2]}")


if __name__ == "__main__":
    main()
