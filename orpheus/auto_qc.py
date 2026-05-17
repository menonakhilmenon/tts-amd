import os
import re
import csv
import shutil
import numpy as np
from datasets import Dataset, Audio, Value, Features, load_from_disk

CLIPS_DIR = "/var/mnt/hdd/tts-amd/orpheus/training_data/clips"
METADATA_PATH = "/var/mnt/hdd/tts-amd/orpheus/training_data/metadata.csv"
CLEAN_CSV_PATH = "/var/mnt/hdd/tts-amd/orpheus/training_data/metadata_clean.csv"
DATASET_PATH = "/var/mnt/hdd/tts-amd/orpheus/training_data/raw_dataset"

CJK_PATTERN = re.compile(r'[\u3000-\u9fff\u3040-\u30ff\uac00-\ud7af\uff00-\uffef]')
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
MIN_TEXT_LENGTH = 5


def is_only_punctuation(text):
    return not any(c.isalnum() for c in text)


def is_repeated_chars(text):
    words = text.lower().split()
    if len(words) < 3:
        return False
    unique_words = set(words)
    if len(unique_words) == 1 and len(words) >= 3:
        return True
    return False


def check_clip(row):
    text = row["text"].strip()
    filename = row["filename"]
    reasons = []

    if len(text) < MIN_TEXT_LENGTH:
        reasons.append("too short (<5 chars)")

    if CJK_PATTERN.search(text):
        reasons.append("contains CJK characters")

    if is_only_punctuation(text):
        reasons.append("only punctuation/symbols")

    if text.lower().rstrip(".!?)") in HALLUCINATIONS:
        reasons.append("Whisper hallucination")

    if is_repeated_chars(text):
        reasons.append("repeated characters/words")

    return reasons


def main():
    with open(METADATA_PATH, "r") as f:
        reader = csv.DictReader(f)
        rows = list(reader)

    print(f"Loaded {len(rows)} clips from metadata")
    print("=" * 70)

    removed = []
    kept = []

    for row in rows:
        reasons = check_clip(row)
        if reasons:
            removed.append((row, reasons))
            print(f"  REMOVED: {row['filename']}")
            for r in reasons:
                print(f"           -> {r}")
            print(f"           Text: {row['text'][:80]}")
        else:
            kept.append(row)

    print("=" * 70)
    print(f"\nSummary: {len(rows)} total -> {len(kept)} kept, {len(removed)} removed")

    kept_filenames = {row["filename"] for row in kept}

    for row, _ in removed:
        clip_path = os.path.join(CLIPS_DIR, row["filename"])
        if os.path.exists(clip_path):
            os.remove(clip_path)
            print(f"  Deleted: {row['filename']}")

    with open(CLEAN_CSV_PATH, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["filename", "text", "emotion_raw", "emotion_confidence", "emotion_tag", "duration_s"])
        writer.writeheader()
        for row in kept:
            writer.writerow(row)
    print(f"\nCleaned metadata saved to {CLEAN_CSV_PATH}")

    print("\nRebuilding HuggingFace dataset...")
    texts = []
    audio_paths = []
    sources = []

    for row in kept:
        clip_path = os.path.join(CLIPS_DIR, row["filename"])
        if not os.path.exists(clip_path):
            print(f"  WARNING: clip not found, skipping: {row['filename']}")
            continue
        texts.append(row["text"])
        audio_paths.append(clip_path)
        sources.append("ignis")

    features = Features({
        "text": Value("string"),
        "audio": Audio(sampling_rate=24000),
        "source": Value("string"),
    })

    dataset = Dataset.from_dict(
        {"text": texts, "audio": audio_paths, "source": sources},
        features=features,
    )

    if os.path.exists(DATASET_PATH):
        shutil.rmtree(DATASET_PATH)
    dataset.save_to_disk(DATASET_PATH)
    print(f"Dataset saved: {len(dataset)} examples")

    print("\n" + "=" * 70)
    print("QC COMPLETE")
    print(f"  Original:  {len(rows)}")
    print(f"  Removed:   {len(removed)}")
    print(f"  Kept:      {len(kept)}")
    print(f"  Dataset:   {DATASET_PATH} ({len(dataset)} examples)")
    print("=" * 70)


if __name__ == "__main__":
    main()
