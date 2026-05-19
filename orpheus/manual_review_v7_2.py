import os
import sys
import csv
import shutil
import subprocess

METADATA_PATH = "/var/mnt/hdd/tts-amd/orpheus/training_data_v7_2/final_clean/metadata.csv"
WAV_DIR = "/var/mnt/hdd/tts-amd/orpheus/training_data_v7_2/final_clean"
REVIEW_CSV = "/var/mnt/hdd/tts-amd/orpheus/training_data_v7_2/manual_review.csv"
FINAL_DIR = "/var/mnt/hdd/tts-amd/orpheus/training_data_v7_2/final_reviewed"
FINAL_CSV = "/var/mnt/hdd/tts-amd/orpheus/training_data_v7_2/final_reviewed/metadata.csv"


def _find_player():
    for cmd in ["paplay", "aplay", "ffplay"]:
        if shutil.which(cmd):
            return cmd
    return None


def play_wav(path):
    player = _find_player()
    if player is None:
        print("  (No audio player found (tried paplay, aplay, ffplay), skipping playback)")
        return
    try:
        if player == "ffplay":
            subprocess.run([player, "-nodisp", "-autoexit", path])
        elif player == "paplay":
            subprocess.run([player, path])
        else:
            subprocess.run([player, "-q", path])
    except KeyboardInterrupt:
        print()


def main():
    if not os.path.exists(METADATA_PATH):
        print(f"Metadata not found: {METADATA_PATH}")
        print("Run the pipeline through Phase 3c (re-validation) first.")
        sys.exit(1)

    with open(METADATA_PATH, "r") as f:
        reader = csv.DictReader(f)
        rows = list(reader)

    if not rows:
        print("No clips to review.")
        return

    print(f"Found {len(rows)} clips to review (from final_clean/)")
    print("Commands: g=good, b=bad, s=skip, q=quit")
    print("=" * 60)

    reviewed = []
    existing = {}

    if os.path.exists(REVIEW_CSV):
        with open(REVIEW_CSV, "r") as f:
            reader = csv.DictReader(f)
            for row in reader:
                existing[row["filename"]] = row
        print(f"Loaded {len(existing)} existing reviews (resuming)")

    os.makedirs(FINAL_DIR, exist_ok=True)

    for i, row in enumerate(rows):
        filename = row["filename"]
        text = row["text"]
        wav_path = os.path.join(WAV_DIR, filename)

        if filename in existing:
            rating = existing[filename]["rating"]
            reviewed.append({"filename": filename, "text": text, "rating": rating})
            if rating == "g":
                dst = os.path.join(FINAL_DIR, filename)
                if os.path.exists(wav_path) and not os.path.exists(dst):
                    shutil.copy2(wav_path, dst)
            continue

        if not os.path.exists(wav_path):
            print(f"  [{i+1}/{len(rows)}] SKIP (file missing): {filename}")
            continue

        print(f"\n[{i+1}/{len(rows)}] {filename}")
        print(f"  Text: {text}")

        play_wav(wav_path)

        while True:
            try:
                cmd = input("  Rating [g/b/s/q]: ").strip().lower()
            except (KeyboardInterrupt, EOFError):
                cmd = "q"

            if cmd in ("g", "b", "s", "q"):
                break
            print("  Enter g, b, s, or q")

        if cmd == "q":
            print("Stopping review.")
            break

        if cmd == "s":
            print("  Skipped.")
            continue

        reviewed.append({"filename": filename, "text": text, "rating": cmd})

        if cmd == "g":
            shutil.copy2(wav_path, os.path.join(FINAL_DIR, filename))
            print(f"  Marked GOOD -> copied to final_reviewed/")
        elif cmd == "b":
            print(f"  Marked BAD.")

        with open(REVIEW_CSV, "w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=["filename", "text", "rating"])
            writer.writeheader()
            writer.writerows(reviewed)

    good = [r for r in reviewed if r["rating"] == "g"]
    bad = [r for r in reviewed if r["rating"] == "b"]

    with open(REVIEW_CSV, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["filename", "text", "rating"])
        writer.writeheader()
        writer.writerows(reviewed)

    with open(FINAL_CSV, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["filename", "text"])
        writer.writeheader()
        for r in good:
            writer.writerow({"filename": r["filename"], "text": r["text"]})

    print("\n" + "=" * 60)
    print("MANUAL REVIEW SUMMARY")
    print("=" * 60)
    print(f"Total reviewed:  {len(reviewed)}")
    print(f"  Good:         {len(good)}")
    print(f"  Bad:          {len(bad)}")
    print(f"Review saved:    {REVIEW_CSV}")
    print(f"Final clean:     {FINAL_DIR} ({len(good)} files)")
    print(f"Final metadata:  {FINAL_CSV}")


if __name__ == "__main__":
    main()
