import torch
import torchaudio.transforms as T
from snac import SNAC
from transformers import AutoTokenizer
from datasets import load_from_disk

snac_model = SNAC.from_pretrained("hubertsiuzdak/snac_24khz").to("cuda")
tokenizer = AutoTokenizer.from_pretrained("canopylabs/orpheus-tts-0.1-pretrained")

TOKENIZER_LENGTH = 128256
AUDIO_TOKENS_START = TOKENIZER_LENGTH + 10

START_OF_HUMAN = 128259
END_OF_HUMAN = 128260
START_OF_AI = 128261
START_OF_SPEECH = 128257
END_OF_SPEECH = 128258
END_OF_TEXT = 128009
END_OF_AI = 128262


def tokenize_audio(waveform, sample_rate):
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


def create_input_ids(text, audio_codes, source="ignis"):
    text_prompt = f"{source}: {text}"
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


def preprocess_example(example):
    audio = example["audio"]
    codes = tokenize_audio(audio["array"], audio["sampling_rate"])
    codes = remove_duplicate_frames(codes)
    input_ids = create_input_ids(example["text"], codes, example.get("source", "ignis"))
    example["input_ids"] = input_ids
    example["labels"] = input_ids
    example["attention_mask"] = [1] * len(input_ids)
    return example


raw_dataset = load_from_disk("/var/mnt/hdd/tts-amd/orpheus/training_data/raw_dataset")
print(f"Loaded {len(raw_dataset)} examples")

tokenized_dataset = raw_dataset.map(preprocess_example, desc="Tokenizing audio")
tokenized_dataset.save_to_disk("/var/mnt/hdd/tts-amd/orpheus/training_data/tokenized_dataset")
print(f"Saved tokenized dataset with {len(tokenized_dataset)} examples")
print(f"Sample input_ids length: {len(tokenized_dataset[0]['input_ids'])}")
