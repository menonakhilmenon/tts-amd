import os
import sys
import csv
import shutil
import argparse
import re
import wave
import struct
import numpy as np

INPUT_DIR = "/var/mnt/hdd/tts-amd/orpheus/training_data_v8/synthetic"
METADATA_PATH = "/var/mnt/hdd/tts-amd/orpheus/training_data_v8/synthetic_metadata.csv"
OUTPUT_DIR = "/var/mnt/hdd/tts-amd/orpheus/training_data_v8/synthetic_clean"
OUTPUT_CSV = "/var/mnt/hdd/tts-amd/orpheus/training_data_v8/filter_results.csv"

BLOCKED_WORD = "ignis"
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


def detect_loop(original_text, whisper_text, duration):
    """v8: catch the model's repetition-loop failure mode. Two signals:
    audio much longer than the text could take to say, and the transcript
    literally repeating itself."""
    expected_max = 4.0 + len(original_text) / 9.0
    if duration > expected_max:
        return f"duration {duration:.1f}s > expected {expected_max:.1f}s"
    words = whisper_text.lower().split()
    for n in (2, 3, 4):
        if len(words) < n * 3:
            continue
        for i in range(len(words) - n * 3 + 1):
            if words[i:i + n] == words[i + n:i + 2 * n] == words[i + 2 * n:i + 3 * n]:
                return "repeated phrase: " + " ".join(words[i:i + n])
    return None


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
        rate = wf.getframerate()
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


def check_emotion_energy(wav_path):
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
        return False

    samples = samples / (2 ** (8 * sampwidth - 1))
    if n_channels > 1:
        samples = samples[::n_channels]

    mid = len(samples) // 2
    if mid == 0:
        return False

    first_half = samples[:mid]
    second_half = samples[mid:]

    rms_first = np.sqrt(np.mean(first_half ** 2))
    rms_second = np.sqrt(np.mean(second_half ** 2))

    if rms_first < 1e-8 and rms_second < 1e-8:
        return False

    ratio = rms_first / max(rms_second, 1e-8)
    if ratio > 3.0 or ratio < 0.33:
        return True

    return False


def main():
    global INPUT_DIR, METADATA_PATH, OUTPUT_DIR, OUTPUT_CSV
    parser = argparse.ArgumentParser(description="ASR filtering for v8 synthetic clips")
    parser.add_argument("--model", default="medium", help="Whisper model size (default: medium)")
    parser.add_argument("--start-from", type=int, default=0, help="Resume from file index N")
    parser.add_argument("--input-dir", default=INPUT_DIR)
    parser.add_argument("--metadata", default=METADATA_PATH)
    parser.add_argument("--output-dir", default=OUTPUT_DIR)
    parser.add_argument("--output-csv", default=OUTPUT_CSV)
    args = parser.parse_args()
    INPUT_DIR = args.input_dir
    METADATA_PATH = args.metadata
    OUTPUT_DIR = args.output_dir
    OUTPUT_CSV = args.output_csv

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

    results = []
    counts = {
        "ok": 0,
        "leak": 0,
        "empty": 0,
        "short": 0,
        "long": 0,
        "silent": 0,
        "weak_emotion": 0,
        "loop": 0,
        "mismatch": 0,
        "borderline": 0,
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

        has_ignis = BLOCKED_WORD in whisper_text.lower()
        garbled = is_garbled(whisper_text)

        if has_ignis:
            results.append((wav_name, original_text, whisper_text, "leak", "ignis_detected"))
            counts["leak"] += 1
            continue

        if garbled or not whisper_text:
            results.append((wav_name, original_text, whisper_text, "empty", "garbled_or_empty"))
            counts["empty"] += 1
            continue

        # v8: loops are rejected outright — training on a looped clip would
        # teach the model the exact behaviour we are trying to remove.
        loop_reason = detect_loop(text_for_compare, whisper_text, duration)
        if loop_reason:
            results.append((wav_name, original_text, whisper_text, "loop", loop_reason))
            counts["loop"] += 1
            continue

        has_emotion_tag = bool(EMOTION_TAG_RE.search(original_text))
        has_weak_emotion = False

        if has_emotion_tag:
            has_weak_emotion = not check_emotion_energy(wav_path)

        status = "ok"
        reason = ""

        # v8: the similarity check REJECTS instead of merely flagging —
        # v7_2 kept low-similarity clips and thereby trained on mangled
        # words. Only clips Whisper can verify make the dataset.
        sim = text_similarity(whisper_text, text_for_compare)
        if len(text_for_compare.split()) > 2:
            if sim < 0.40:
                results.append((wav_name, original_text, whisper_text,
                                "mismatch", f"sim={sim:.2f}"))
                counts["mismatch"] += 1
                continue
            if sim < 0.62:
                status = "borderline"
                reason = f"sim={sim:.2f}"

        if status == "ok" and has_weak_emotion:
            status = "weak_emotion"
            reason = reason or "low_energy_variation"

        results.append((wav_name, original_text, whisper_text, status, reason))
        counts[status] += 1

        if status in ("ok", "weak_emotion"):
            shutil.copy2(wav_path, os.path.join(OUTPUT_DIR, wav_name))

        if (idx + 1) % 25 == 0:
            total_done = args.start_from + idx + 1
            kept = counts["ok"] + counts["weak_emotion"]
            rej = counts["leak"] + counts["empty"] + counts["short"] + counts["long"] + counts["silent"]
            print(f"  [{total_done}/{len(wav_files) + args.start_from}] kept={kept} rejected={rej} | {wav_name}: {status} -> {whisper_text[:60]}")

    with open(OUTPUT_CSV, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["filename", "text_original", "text_asr", "status", "reason"])
        for item in results:
            writer.writerow(item)

    print("\n" + "=" * 60)
    print("V7_2 ASR FILTERING SUMMARY")
    print("=" * 60)
    total = len(results)
    print(f"Total processed:     {total}")
    print(f"  OK:               {counts['ok']}")
    print(f"  Weak emotion:     {counts['weak_emotion']}")
    print(f"  Borderline sim:   {counts['borderline']}")
    print(f"  Loop:             {counts['loop']}")
    print(f"  ASR mismatch:     {counts['mismatch']}")
    print(f"  Leak (ignis):     {counts['leak']}")
    print(f"  Empty/garbled:    {counts['empty']}")
    print(f"  Too short:        {counts['short']}")
    print(f"  Too long:         {counts['long']}")
    print(f"  Silent/low energy:{counts['silent']}")
    print(f"Clean clips copied to: {OUTPUT_DIR}")
    print(f"Results written to:    {OUTPUT_CSV}")

    if counts["leak"] > 0:
        print(f"\n--- Clips with '{BLOCKED_WORD}' detected ---")
        for item in results:
            if item[3] == "leak":
                print(f"  {item[0]}: original='{item[1]}' asr='{item[2]}'")

    if counts["weak_emotion"] > 0:
        print(f"\n--- Clips with weak emotion variation ---")
        for item in results:
            if item[3] == "weak_emotion":
                print(f"  {item[0]}: original='{item[1]}' asr='{item[2]}'")


if __name__ == "__main__":
    main()
