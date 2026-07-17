#!/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python
"""Assemble the v11 dataset: game-extracted Ignis clips ONLY.

No synthetic clips this time — v8/v9 showed training on v7_2's own
output degrades articulation (self-distillation drift), and v10 showed
a real+synthetic mix destabilizes generation (bimodal loss). v11 is
pure studio audio: training_data_v11/original (1,609 clips, 75.9 min).

Text format is BARE (train = deploy, per the v8 A/B probe). SNAC
tokenization identical to v8/v10.
"""

import os
import csv
import traceback

import torch
import torchaudio.transforms as T
from snac import SNAC
from transformers import AutoTokenizer
from datasets import Dataset, Audio, Features, Value

BASE_DIR = "/var/mnt/hdd/tts-amd/orpheus"
V11_DIR = os.path.join(BASE_DIR, "training_data_v11")

ORIGINAL_DIR = os.path.join(V11_DIR, "original")
ORIGINAL_CLIPS_DIR = os.path.join(ORIGINAL_DIR, "clips")
ORIGINAL_META = os.path.join(ORIGINAL_DIR, "metadata.csv")

RAW_DATASET_PATH = os.path.join(V11_DIR, "raw_dataset")
TOKENIZED_DATASET_PATH = os.path.join(V11_DIR, "tokenized_dataset")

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


def read_rows():
    print("\n=== Reading v11 original clips ===")
    rows = []
    with open(ORIGINAL_META, "r", newline="") as f:
        for row in csv.DictReader(f):
            filepath = os.path.join(ORIGINAL_CLIPS_DIR, row["filename"])
            if not os.path.exists(filepath):
                print(f"  WARNING: missing file {filepath}")
                continue
            text = row["text"]
            if row.get("emotion_tag"):
                text = f"<{row['emotion_tag']}> {text}"
            rows.append({"text": text, "audio": filepath,
                         "source": "ignis_ffxv_v11"})
    print(f"Read {len(rows)} clips")
    return rows


def build_raw_dataset(rows):
    print("\n=== Building raw HuggingFace Dataset ===")
    features = Features({
        "text": Value("string"),
        "audio": Audio(sampling_rate=SAMPLE_RATE),
        "source": Value("string"),
    })
    ds = Dataset.from_list(rows, features=features)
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
    # BARE text: train = deploy (v8 A/B probe finding, unchanged).
    text_ids = tokenizer.encode(text, add_special_tokens=True)
    text_ids.append(END_OF_TEXT)
    return (
        [START_OF_HUMAN]
        + text_ids
        + [END_OF_HUMAN]
        + [START_OF_AI]
        + [START_OF_SPEECH]
        + audio_codes
        + [END_OF_SPEECH]
        + [END_OF_AI]
    )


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
        rows = read_rows()
        if len(rows) < 1500:
            raise RuntimeError(f"only {len(rows)} clips — dataset incomplete?")
        raw_ds = build_raw_dataset(rows)
        tokenized_ds = tokenize_dataset(raw_ds)

        print("\n" + "=" * 60)
        print("SUMMARY")
        print("=" * 60)
        print(f"Total dataset:        {len(rows)}")
        print(f"Tokenized dataset:    {TOKENIZED_DATASET_PATH}")
        print(f"Sample input_ids length: {len(tokenized_ds[0]['input_ids'])}")
        print("=" * 60)

    except Exception:
        print("\nFATAL ERROR:")
        traceback.print_exc()
        raise


if __name__ == "__main__":
    main()
