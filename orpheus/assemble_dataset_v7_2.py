#!/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python
"""Assemble v7_2 dataset: v7 synthetic clean clips (no emotion tags) + v7_2 final reviewed clips (with emotion tags)."""

import os
import csv
import traceback

import torch
import torchaudio.transforms as T
from snac import SNAC
from transformers import AutoTokenizer
from datasets import Dataset, Audio, Features, Value

BASE_DIR = "/var/mnt/hdd/tts-amd/orpheus"
V7_2_DIR = os.path.join(BASE_DIR, "training_data_v7_2")

SYNTHETIC_CLIPS_DIR = os.path.join(BASE_DIR, "ignis_voice_lines", "synthetic_clean")
SYNTHETIC_META = os.path.join(SYNTHETIC_CLIPS_DIR, "metadata.csv")

FINAL_REVIEWED_DIR = os.path.join(V7_2_DIR, "final_reviewed")
FINAL_REVIEWED_META = os.path.join(FINAL_REVIEWED_DIR, "metadata.csv")

RAW_DATASET_PATH = os.path.join(V7_2_DIR, "raw_dataset")
TOKENIZED_DATASET_PATH = os.path.join(V7_2_DIR, "tokenized_dataset")

SAMPLE_RATE = 24000
TOKENIZER_PATH = "canopylabs/orpheus-3b-0.1-ft"

TOKENIZER_LENGTH = 128256
AUDIO_TOKENS_START = TOKENIZER_LENGTH + 10

START_OF_HUMAN = 128259
END_OF_HUMAN = 128260
START_OF_AI = 128261
START_OF_SPEECH = 128257
END_OF_SPEECH = 128258
END_OF_TEXT = 128009
END_OF_AI = 128262


def read_synthetic_metadata():
    print("\n=== Reading synthetic clean metadata (v7, no emotion tags) ===")
    rows = []
    with open(SYNTHETIC_META, "r", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            filepath = os.path.join(SYNTHETIC_CLIPS_DIR, row["filename"])
            if not os.path.exists(filepath):
                print(f"  WARNING: missing file {filepath}")
                continue
            rows.append({
                "filename": row["filename"],
                "text": row["text"],
                "filepath": filepath,
            })
    print(f"Read {len(rows)} synthetic entries")
    return rows


def read_final_reviewed_metadata():
    print("\n=== Reading final reviewed metadata (v7_2, with emotion tags) ===")
    rows = []
    with open(FINAL_REVIEWED_META, "r", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            filepath = os.path.join(FINAL_REVIEWED_DIR, row["filename"])
            if not os.path.exists(filepath):
                print(f"  WARNING: missing file {filepath}")
                continue
            rows.append({
                "filename": row["filename"],
                "text": row["text"],
                "filepath": filepath,
            })
    print(f"Read {len(rows)} final reviewed entries")
    return rows


def build_raw_dataset(synthetic_rows, final_reviewed_rows):
    print("\n=== Building raw HuggingFace Dataset ===")
    dataset_rows = []
    for row in synthetic_rows:
        dataset_rows.append({
            "text": row["text"],
            "audio": row["filepath"],
            "source": "ignis",
        })
    for row in final_reviewed_rows:
        dataset_rows.append({
            "text": row["text"],
            "audio": row["filepath"],
            "source": "ignis_v7_2",
        })

    features = Features({
        "text": Value("string"),
        "audio": Audio(sampling_rate=SAMPLE_RATE),
        "source": Value("string"),
    })
    ds = Dataset.from_list(dataset_rows, features=features)
    ds.save_to_disk(RAW_DATASET_PATH)
    print(f"Raw dataset saved to {RAW_DATASET_PATH} ({len(ds)} samples)")
    return ds


def tokenize_audio(waveform, sample_rate, snac_model):
    waveform = torch.from_numpy(waveform).unsqueeze(0).to(dtype=torch.float32)
    waveform = T.Resample(orig_freq=sample_rate, new_freq=24000)(waveform)
    waveform = waveform.unsqueeze(0).to("cuda")

    with torch.inference_mode():
        codes = snac_model.encode(waveform)

    all_codes = []
    for i in range(codes[0].shape[1]):
        all_codes.append(codes[0][0][i].item() + AUDIO_TOKENS_START)
        all_codes.append(codes[1][0][2 * i].item() + AUDIO_TOKENS_START + 4096)
        all_codes.append(codes[2][0][4 * i].item() + AUDIO_TOKENS_START + 2 * 4096)
        all_codes.append(codes[2][0][(4 * i) + 1].item() + AUDIO_TOKENS_START + 3 * 4096)
        all_codes.append(codes[1][0][(2 * i) + 1].item() + AUDIO_TOKENS_START + 4 * 4096)
        all_codes.append(codes[2][0][(4 * i) + 2].item() + AUDIO_TOKENS_START + 5 * 4096)
        all_codes.append(codes[2][0][(4 * i) + 3].item() + AUDIO_TOKENS_START + 6 * 4096)

    return all_codes


def remove_duplicate_frames(codes_list):
    if len(codes_list) % 7 != 0:
        return codes_list
    result = codes_list[:7]
    for i in range(7, len(codes_list), 7):
        if codes_list[i] != result[-7]:
            result.extend(codes_list[i : i + 7])
    return result


def create_input_ids(text, audio_codes, tokenizer):
    text_prompt = f"__ignis__: {text}"
    text_ids = tokenizer.encode(text_prompt, add_special_tokens=True)
    text_ids.append(END_OF_TEXT)

    input_ids = (
        [START_OF_HUMAN]
        + text_ids
        + [END_OF_HUMAN]
        + [START_OF_AI]
        + [START_OF_SPEECH]
        + audio_codes
        + [END_OF_SPEECH]
        + [END_OF_AI]
    )
    return input_ids


def tokenize_dataset(raw_ds):
    print("\n=== Tokenizing with SNAC ===")
    print("Loading SNAC model...")
    snac_model = SNAC.from_pretrained("hubertsiuzdak/snac_24khz").to("cuda")
    print(f"Loading tokenizer from {TOKENIZER_PATH}")
    tokenizer = AutoTokenizer.from_pretrained(TOKENIZER_PATH)

    def preprocess_example(example):
        audio = example["audio"]
        codes = tokenize_audio(audio["array"], audio["sampling_rate"], snac_model)
        codes = remove_duplicate_frames(codes)
        input_ids = create_input_ids(example["text"], codes, tokenizer)
        example["input_ids"] = input_ids
        example["labels"] = input_ids
        example["attention_mask"] = [1] * len(input_ids)
        return example

    tokenized_ds = raw_ds.map(preprocess_example, desc="Tokenizing audio")
    tokenized_ds.save_to_disk(TOKENIZED_DATASET_PATH)
    print(f"Tokenized dataset saved to {TOKENIZED_DATASET_PATH} ({len(tokenized_ds)} examples)")
    return tokenized_ds


def main():
    try:
        synthetic_rows = read_synthetic_metadata()
        n_synthetic = len(synthetic_rows)

        final_reviewed_rows = read_final_reviewed_metadata()
        n_final_reviewed = len(final_reviewed_rows)

        raw_ds = build_raw_dataset(synthetic_rows, final_reviewed_rows)
        tokenized_ds = tokenize_dataset(raw_ds)

        total = n_synthetic + n_final_reviewed

        print("\n" + "=" * 60)
        print("SUMMARY")
        print("=" * 60)
        print(f"Synthetic clips (v7, no emotion tags): {n_synthetic}")
        print(f"Final reviewed clips (v7_2, with emotion tags): {n_final_reviewed}")
        print(f"Total dataset:     {total}")
        print(f"\nRaw dataset:       {RAW_DATASET_PATH}")
        print(f"Tokenized dataset: {TOKENIZED_DATASET_PATH}")
        print(f"\nTokenized features: {list(tokenized_ds.features.keys())}")
        print(f"Sample input_ids length: {len(tokenized_ds[0]['input_ids'])}")
        print("=" * 60)

    except Exception:
        print("\nFATAL ERROR:")
        traceback.print_exc()
        raise


if __name__ == "__main__":
    main()
