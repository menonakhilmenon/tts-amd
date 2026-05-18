import os
import sys
import csv
import shutil
import argparse
import re

INPUT_DIR = "/var/mnt/hdd/tts-amd/orpheus/training_data_v3/synthetic_trimmed"
METADATA_PATH = "/var/mnt/hdd/tts-amd/orpheus/training_data_v3/synthetic_trimmed_metadata.csv"
OUTPUT_DIR = "/var/mnt/hdd/tts-amd/orpheus/training_data_v3/synthetic_clean"
OUTPUT_CSV = "/var/mnt/hdd/tts-amd/orpheus/training_data_v3/synthetic_clean_metadata.csv"

BLOCKED_WORD = "ignis"
MIN_TEXT_LEN = 3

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
    if len(text) < MIN_TEXT_LEN:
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


def text_similarity(a, b):
    a_words = set(a.lower().split())
    b_words = set(b.lower().split())
    if not a_words or not b_words:
        return 0.0
    intersection = a_words & b_words
    union = a_words | b_words
    return len(intersection) / len(union)


def main():
    parser = argparse.ArgumentParser(description="ASR filtering for synthetic Orpheus Ignis clips")
    parser.add_argument("--model", default="medium", help="Whisper model size (default: medium)")
    parser.add_argument("--start-from", type=int, default=0, help="Resume from file index N")
    args = parser.parse_args()

    import whisper
    import torch

    print(f"Loading Whisper '{args.model}' model...")
    model = whisper.load_model(args.model)
    device_name = next(model.parameters()).device
    print(f"Model loaded on: {device_name}")

    with open(METADATA_PATH, "r") as f:
        reader = csv.DictReader(f)
        metadata = {row["filename"]: row["text"] for row in reader}

    wav_files = sorted(f for f in os.listdir(INPUT_DIR) if f.endswith(".wav"))
    if args.start_from > 0:
        wav_files = wav_files[args.start_from:]
        print(f"Resuming from index {args.start_from}, {len(wav_files)} files remaining")

    os.makedirs(OUTPUT_DIR, exist_ok=True)

    results = {"kept": [], "rejected_ignis": [], "rejected_empty": [], "kept_mismatch": []}

    for idx, wav_name in enumerate(wav_files):
        wav_path = os.path.join(INPUT_DIR, wav_name)
        original_text = metadata.get(wav_name, "")

        try:
            result = model.transcribe(wav_path, fp16=True)
            whisper_text = result["text"].strip()
        except Exception as e:
            print(f"  Error transcribing {wav_name}: {e}")
            results["rejected_empty"].append((wav_name, original_text, "", "transcription_error"))
            continue

        has_ignis = BLOCKED_WORD in whisper_text.lower()
        garbled = is_garbled(whisper_text)
        sim = text_similarity(whisper_text, original_text)

        if has_ignis:
            results["rejected_ignis"].append((wav_name, original_text, whisper_text, "ignis_detected"))
            status = "rejected_ignis"
        elif garbled:
            results["rejected_empty"].append((wav_name, original_text, whisper_text, "empty_garbled"))
            status = "rejected_empty"
        elif sim < 0.3 and len(original_text.split()) > 2:
            results["kept_mismatch"].append((wav_name, original_text, whisper_text, f"low_sim={sim:.2f}"))
            status = "kept_mismatch"
            shutil.copy2(wav_path, os.path.join(OUTPUT_DIR, wav_name))
        else:
            results["kept"].append((wav_name, original_text, whisper_text, "ok"))
            status = "kept"
            shutil.copy2(wav_path, os.path.join(OUTPUT_DIR, wav_name))

        if (idx + 1) % 25 == 0:
            total_done = args.start_from + idx + 1
            kept_count = len(results["kept"]) + len(results["kept_mismatch"])
            rej_count = len(results["rejected_ignis"]) + len(results["rejected_empty"])
            print(f"  [{total_done}/{len(wav_files) + args.start_from}] kept={kept_count} rejected={rej_count} | {wav_name}: {status} -> {whisper_text[:60]}")

    with open(OUTPUT_CSV, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["filename", "text", "whisper_text", "status"])
        for category, items in results.items():
            for item in items:
                writer.writerow([item[0], item[1], item[2], item[3]])

    print("\n" + "=" * 60)
    print("ASR FILTERING SUMMARY")
    print("=" * 60)
    total = sum(len(v) for v in results.values())
    print(f"Total processed: {total}")
    print(f"  Kept (clean):        {len(results['kept'])}")
    print(f"  Kept (mismatch):     {len(results['kept_mismatch'])}")
    print(f"  Rejected (ignis):    {len(results['rejected_ignis'])}")
    print(f"  Rejected (empty):    {len(results['rejected_empty'])}")
    print(f"Clean clips copied to: {OUTPUT_DIR}")
    print(f"Metadata written to:   {OUTPUT_CSV}")

    if results["rejected_ignis"]:
        print(f"\n--- Clips with '{BLOCKED_WORD}' detected ---")
        for item in results["rejected_ignis"]:
            print(f"  {item[0]}: original='{item[1]}' whisper='{item[2]}'")

    if results["kept_mismatch"]:
        print(f"\n--- Kept but low similarity ---")
        for item in results["kept_mismatch"][:10]:
            print(f"  {item[0]}: original='{item[1]}' whisper='{item[2]}' ({item[3]})")


if __name__ == "__main__":
    main()
