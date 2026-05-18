#!/usr/bin/env python3
"""Aggressive cleanup of synthetic clips based on existing Whisper transcriptions.

Uses prefix-detection heuristics to catch "ignis" leakage that Whisper
misrecognizes as similar-sounding garbled words (e.g. "asian", "agents",
"vision", "in yes", "inus", "easiness", etc.).

The key insight: the model inserts the word "ignis" before the actual text.
Whisper transcribes it as various garbled words, but the PATTERN is always
the same — an extra word/phrase at the start that doesn't belong.

Reads the existing synthetic_clean_metadata.csv (already has Whisper
transcriptions) so this runs instantly without re-transcribing.
"""

import csv
import os
import re
import shutil
import string

METADATA_CSV = "/var/mnt/hdd/tts-amd/orpheus/training_data_v3/synthetic_clean_metadata.csv"
OUTPUT_CSV = "/var/mnt/hdd/tts-amd/orpheus/training_data_v3/synthetic_clean_metadata_v2.csv"
SOURCE_DIR = "/var/mnt/hdd/tts-amd/orpheus/training_data_v3/synthetic_trimmed"
CLEAN_DIR = "/var/mnt/hdd/tts-amd/orpheus/training_data_v3/synthetic_clean"

BLOCKED_WORD = "ignis"


def normalize(s):
    return s.lower().strip(string.punctuation).strip()


def edit_distance(a, b):
    if len(a) < len(b):
        return edit_distance(b, a)
    if len(b) == 0:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a):
        curr = [i + 1]
        for j, cb in enumerate(b):
            curr.append(min(prev[j + 1] + 1, curr[j] + 1, prev[j] + (ca != cb)))
        prev = curr
    return prev[-1]


def words_match(whisper_word, original_word):
    if whisper_word == original_word:
        return True
    w, o = whisper_word.lower(), original_word.lower()
    if len(w) >= 4 and len(o) >= 4:
        if edit_distance(w, o) <= 2:
            return True
        if w in o or o in w:
            return True
    if abs(len(w) - len(o)) <= 1:
        return w.startswith(o) or o.startswith(w)
    return False


def _verify_anchor(w_words, w_start, o_words, o_start):
    checks = min(3, len(o_words) - o_start, len(w_words) - w_start)
    if checks <= 0:
        return True
    matches = 0
    for i in range(checks):
        ww = w_words[w_start + i].strip(string.punctuation)
        ow = o_words[o_start + i].strip(string.punctuation)
        if words_match(ww, ow):
            matches += 1
    return matches >= min(2, checks)


def has_prefix_mismatch(original, whisper):
    o_words = original.lower().strip().split()
    w_words = whisper.lower().strip().split()
    if not o_words or not w_words:
        return False, ""

    unverified_prefix = None
    max_offset = min(3, len(o_words))

    for word_offset in range(max_offset):
        target = o_words[word_offset].strip(string.punctuation)
        if not target:
            continue

        prefix_words = []
        for ww in w_words:
            ww_clean = ww.strip(string.punctuation)
            if ww_clean and words_match(ww_clean, target):
                w_pos = len(prefix_words)
                verified = _verify_anchor(w_words, w_pos + 1, o_words, word_offset + 1)
                if verified:
                    return True, " ".join(prefix_words)
                if word_offset == 0 and unverified_prefix is None:
                    unverified_prefix = list(prefix_words)

            prefix_words.append(ww_clean)
            if len(prefix_words) > 8:
                break

    if unverified_prefix is not None:
        return True, " ".join(unverified_prefix)

    return False, ""


def prefix_sounds_like_ignis(prefix):
    prefix = prefix.lower().strip(string.punctuation).strip()
    if not prefix or len(prefix) < 2:
        return False
    if edit_distance(prefix, BLOCKED_WORD) <= 3:
        return True
    if prefix.endswith("ness") or prefix.endswith("ous") or prefix.endswith("ius"):
        stem = prefix.rstrip("ness").rstrip("ous").rstrip("ius")
        if edit_distance(stem, "ign") <= 2:
            return True
    if prefix.startswith("is") and len(prefix) <= 6:
        return True
    if prefix.startswith("in") and len(prefix) <= 6 and prefix not in ("in", "into", "inside"):
        return True
    return False


KNOWN_MISRECOGNITIONS = {
    "asian", "agents", "ageness", "easiness", "isness", "endness", "giveness",
    "vision", "ifness", "igenous", "igini", "iginus", "aeneas", "ishinus",
    "isham", "ishna", "ishman's", "ishmos", "isinus", "isian", "ismoth",
    "isner", "isinas", "isenas", "isenus", "isnas", "isnia",
    "izhen", "izhun", "izanos", "izhon", "ijna", "ijnos", "ineos", "inry",
    "hysion", "hyson", "injus", "injurous", "injurious", "indius",
    "inunet", "injunet", "enjj", "enjjj", "enjus", "ejn", "ejnos",
    "easys", "easiers", "easier", "emmas", "ezhm", "isma",
    "in yes", "in us", "in this", "in you", "is us", "is ya",
    "even us", "even it", "here this", "is this", "is not",
    "is ya", "is it", "is wisdom", "is protocol", "is perhaps",
    "is nice", "in you", "imn", "innis", "inya",
    "bidness", "ifness", "images", "ian",
    "amos", "ava", "aim", "ews", "beer",
    "immerse-ting", "inner", "ishen",
    "eeeeeeeemm", "eeeeeeemm", "eeeeeeeeemm", "eeeeeeeeeemm",
    "age",
}

SAFE_PREFIXES = {
    "so", "well", "oh", "hmm", "yes", "no", "right",
    "he does", "it seems",
}

WHISPER_FILLERS = {"hmm", "um", "uh", "ah", "oh"}


def is_clean_clip(original, whisper):
    has_ignis = BLOCKED_WORD in whisper.lower()
    if has_ignis:
        return False, "rejected_ignis"

    has_prefix, prefix = has_prefix_mismatch(original, whisper)
    if has_prefix:
        prefix_norm = normalize(prefix)
        prefix_words = prefix_norm.split()

        if not prefix_words:
            return True, "kept"

        if prefix_norm in SAFE_PREFIXES:
            return True, "kept"

        is_just_filler = all(w in WHISPER_FILLERS for w in prefix_words)
        if is_just_filler and len(prefix_words) <= 1:
            return True, "kept"

        if prefix_norm in KNOWN_MISRECOGNITIONS:
            return False, "rejected_prefix"

        for pw in prefix_words:
            pw_clean = pw.strip(string.punctuation)
            if pw_clean in KNOWN_MISRECOGNITIONS:
                return False, "rejected_prefix"
            if prefix_sounds_like_ignis(pw_clean):
                return False, "rejected_prefix"

        for pw in prefix_words:
            pw_clean = pw.strip(string.punctuation)
            if len(pw_clean) >= 3 and edit_distance(pw_clean, BLOCKED_WORD) <= 3:
                return False, "rejected_prefix"

        if re.match(r'^[A-Z][a-z]*[,.]', whisper) or re.match(r'^[A-Z]{2,}[,.]', whisper):
            return False, "rejected_prefix"

        if len(prefix_words) == 1 and len(prefix_words[0]) <= 8:
            return False, "rejected_prefix"
    else:
        w_words = whisper.lower().strip().split()
        o_words = original.lower().strip().split()
        if w_words and o_words:
            first_w = w_words[0].strip(string.punctuation)
            first_o = o_words[0].strip(string.punctuation)

            if len(first_w) <= 2 and first_w != first_o and not words_match(first_w, first_o):
                return False, "rejected_prefix"

            if len(first_w) >= 5 and first_w not in original.lower():
                is_similar = any(
                    edit_distance(first_w, ow.strip(string.punctuation)) <= 2
                    for ow in o_words
                )
                if not is_similar:
                    if first_w in KNOWN_MISRECOGNITIONS:
                        return False, "rejected_prefix"
                    if prefix_sounds_like_ignis(first_w):
                        return False, "rejected_prefix"
                    if edit_distance(first_w, first_o) > 2:
                        return False, "rejected_prefix"

            if 3 <= len(first_w) <= 4 and first_w != first_o and not words_match(first_w, first_o):
                if first_w not in original.lower():
                    if prefix_sounds_like_ignis(first_w):
                        return False, "rejected_prefix"
                    if edit_distance(first_w, first_o) > 2 and edit_distance(first_w, BLOCKED_WORD) <= 4:
                        return False, "rejected_prefix"

    return True, "kept"


def main():
    with open(METADATA_CSV, "r") as f:
        reader = csv.DictReader(f)
        rows = list(reader)

    results = {"kept": [], "rejected_ignis": [], "rejected_prefix": [], "rejected_garbled": []}

    for row in rows:
        filename = row["filename"]
        original = row["text"]
        whisper_text = row["whisper_text"]
        old_status = row["status"]

        if not whisper_text or len(whisper_text.strip()) < 2:
            results["rejected_garbled"].append((filename, original, whisper_text, "empty"))
            continue

        clean, status = is_clean_clip(original, whisper_text)

        if clean:
            results["kept"].append((filename, original, whisper_text, "kept"))
        else:
            results[status].append((filename, original, whisper_text, status))

    if os.path.exists(CLEAN_DIR):
        for f in os.listdir(CLEAN_DIR):
            os.remove(os.path.join(CLEAN_DIR, f))
    os.makedirs(CLEAN_DIR, exist_ok=True)

    for item in results["kept"]:
        src = os.path.join(SOURCE_DIR, item[0])
        dst = os.path.join(CLEAN_DIR, item[0])
        if os.path.exists(src):
            shutil.copy2(src, dst)

    with open(OUTPUT_CSV, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["filename", "text", "whisper_text", "status"])
        for cat in ["kept", "rejected_ignis", "rejected_prefix", "rejected_garbled"]:
            for item in results[cat]:
                writer.writerow(item)

    total = sum(len(v) for v in results.values())
    print("=" * 60)
    print("AGGRESSIVE CLEANUP SUMMARY")
    print("=" * 60)
    print(f"Total reviewed:    {total}")
    print(f"  Kept:            {len(results['kept'])}")
    print(f"  Rejected (ignis): {len(results['rejected_ignis'])}")
    print(f"  Rejected (prefix): {len(results['rejected_prefix'])}")
    print(f"  Rejected (garbled): {len(results['rejected_garbled'])}")
    print()

    print("--- REJECTED (prefix) ---")
    for item in results["rejected_prefix"]:
        print(f"  {item[0]}: text='{item[1]}' whisper='{item[2]}'")

    print()
    print("--- KEPT ---")
    for item in results["kept"]:
        print(f"  {item[0]}: text='{item[1]}' whisper='{item[2]}'")

    print(f"\nClean clips copied to: {CLEAN_DIR}")
    print(f"New metadata: {OUTPUT_CSV}")


if __name__ == "__main__":
    main()
