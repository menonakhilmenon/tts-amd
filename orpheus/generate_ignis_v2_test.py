#!/usr/bin/env python3
"""Test the fine-tuned Ignis Orpheus v2 model with plain text and emotion tags."""

import os
import time
import wave

os.environ.pop("HSA_OVERRIDE_GFX_VERSION", None)
os.environ.pop("HIP_VISIBLE_DEVICES", None)
os.environ["CUDA_VISIBLE_DEVICES"] = "0"

import torch
from transformers import AutoModelForCausalLM, AutoTokenizer
from snac import SNAC

MODEL_PATH = "/var/mnt/hdd/tts-amd/orpheus/ignis_model_merged_v2"
OUTPUT_DIR = "/var/mnt/hdd/tts-amd/orpheus/ignis_v2_test"
SAMPLE_RATE = 24000

TOKENIZER_LENGTH = 128256
START_OF_SPEECH = 128257
END_OF_SPEECH = 128258
START_OF_HUMAN = 128259
END_OF_HUMAN = 128260
START_OF_AI = 128261
END_OF_AI = 128262
END_OF_TEXT = 128009
AUDIO_TOKENS_START = TOKENIZER_LENGTH + 10
CUSTOM_TOKEN_OFFSET = AUDIO_TOKENS_START
CODEBOOK_SIZE = 4096
POS_OFFSETS = [CUSTOM_TOKEN_OFFSET + p * CODEBOOK_SIZE for p in range(7)]

SAMPLE_LINES = [
    ("plain", "I propose an immediate diversion."),
    ("plain", "That is indeed a fine strategy."),
    ("tag", "<sigh> Perhaps we should reconsider our approach."),
    ("tag", "<chuckle> That was rather predictable."),
    ("tag", "<laugh> I didn't expect that outcome!"),
    ("tag", "<gasp> What on earth is that?"),
    ("tag", "<groan> Not again."),
    ("tag", "<yawn> It's been a long day of travel."),
    ("tag", "Honestly, <sigh>, I don't know what to say."),
    ("prefix", "happy I've come up with a new recipe!"),
    ("prefix", "sad I'm afraid the ingredients have spoiled."),
    ("prefix", "whisper We should keep our voices down."),
    ("prefix", "deep Leave this to me."),
    ("prefix", "frustrated This dish simply refuses to cooperate."),
    ("prefix", "excited I've just discovered a remarkable combination of flavors!"),
]


def load_models():
    print("Loading tokenizer...")
    tokenizer = AutoTokenizer.from_pretrained(MODEL_PATH)

    print("Loading model...")
    t0 = time.time()
    model = AutoModelForCausalLM.from_pretrained(
        MODEL_PATH,
        torch_dtype=torch.bfloat16,
        device_map="cuda:0",
    )
    model.eval()
    elapsed = time.time() - t0
    print(f"Model loaded in {elapsed:.1f}s")

    print("Loading SNAC...")
    snac_model = SNAC.from_pretrained("hubertsiuzdak/snac_24khz").to("cuda")

    return model, tokenizer, snac_model


def build_input_ids(tokenizer, text):
    prompt = f"ignis: {text}"
    prompt_tokens = tokenizer.encode(prompt, add_special_tokens=True)

    input_ids = (
        [START_OF_HUMAN]
        + prompt_tokens
        + [END_OF_TEXT, END_OF_HUMAN, START_OF_AI, START_OF_SPEECH]
    )
    return torch.tensor([input_ids], dtype=torch.long, device="cuda")


def extract_audio_tokens(output_ids, input_length):
    generated = output_ids[0, input_length:].tolist()

    sos_idx = None
    eos_idx = None
    for i, tid in enumerate(generated):
        if tid == START_OF_SPEECH:
            sos_idx = i
        elif tid == END_OF_SPEECH:
            eos_idx = i
            break

    if sos_idx is not None and eos_idx is not None:
        tokens = generated[sos_idx + 1 : eos_idx]
    else:
        min_audio = CUSTOM_TOKEN_OFFSET
        max_audio = CUSTOM_TOKEN_OFFSET + 7 * CODEBOOK_SIZE
        tokens = [t for t in generated if min_audio <= t < max_audio]

    print(f"  Audio tokens: {len(tokens)}")
    return tokens


def group_tokens_to_codebooks(tokens):
    if len(tokens) % 7 != 0:
        print(f"  Truncating {len(tokens)} tokens to {len(tokens) - len(tokens) % 7} (div by 7)")
        tokens = tokens[: len(tokens) - (len(tokens) % 7)]

    if not tokens:
        return None

    num_frames = len(tokens) // 7
    cb0, cb1, cb2 = [], [], []

    for i in range(num_frames):
        base = i * 7
        cb0.append(tokens[base + 0] - POS_OFFSETS[0])
        cb1.append(tokens[base + 1] - POS_OFFSETS[1])
        cb2.append(tokens[base + 2] - POS_OFFSETS[2])
        cb2.append(tokens[base + 3] - POS_OFFSETS[3])
        cb1.append(tokens[base + 4] - POS_OFFSETS[4])
        cb2.append(tokens[base + 5] - POS_OFFSETS[5])
        cb2.append(tokens[base + 6] - POS_OFFSETS[6])

    codes = [
        torch.tensor([cb0], dtype=torch.long, device="cuda"),
        torch.tensor([cb1], dtype=torch.long, device="cuda"),
        torch.tensor([cb2], dtype=torch.long, device="cuda"),
    ]
    print(f"  Codebook frames: {num_frames}, cb0={len(cb0)} cb1={len(cb1)} cb2={len(cb2)}")
    return codes


def decode_audio(snac_model, codes):
    with torch.no_grad():
        audio = snac_model.decode(codes)
    return audio.squeeze().cpu().numpy()


def save_wav(audio_np, path):
    audio_int16 = (audio_np * 32767).clip(-32768, 32767).astype("<i2")
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(audio_int16.tobytes())
    duration = len(audio_int16) / SAMPLE_RATE
    print(f"  Saved: {path} ({duration:.2f}s)")
    return duration


def sanitize_filename(text):
    clean = text.replace("<", "").replace(">", "").replace(":", "")
    clean = clean.replace(" ", "_").replace(".", "").replace("?", "")
    clean = clean.replace("'", "").replace(",", "").replace("!", "").replace("/", "")
    clean = clean.replace("...", "")
    return clean[:60]


def generate_one(model, tokenizer, snac_model, category, text, idx, total):
    label = f"[{category}]"
    print(f"\n[{idx+1}/{total}] {label} \"{text}\"")

    input_ids = build_input_ids(tokenizer, text)
    input_length = input_ids.shape[1]
    print(f"  Input tokens: {input_length}, last 6: {input_ids[0, -6:].tolist()}")

    t0 = time.time()
    with torch.no_grad():
        output_ids = model.generate(
            input_ids,
            max_new_tokens=2048,
            temperature=0.6,
            top_p=0.9,
            do_sample=True,
            repetition_penalty=1.1,
            eos_token_id=[END_OF_TEXT, END_OF_SPEECH],
        )
    gen_time = time.time() - t0
    new_tokens = output_ids.shape[1] - input_length
    print(f"  Generated {new_tokens} tokens in {gen_time:.1f}s")

    if new_tokens <= 0:
        print("  WARNING: No tokens generated!")
        return False

    generated_list = output_ids[0, input_length:].tolist()
    print(f"  First 20 output tokens: {generated_list[:20]}")

    audio_tokens = extract_audio_tokens(output_ids, input_length)
    if not audio_tokens:
        print("  WARNING: No audio tokens found!")
        return False

    codes = group_tokens_to_codebooks(audio_tokens)
    if codes is None:
        print("  WARNING: Empty codebooks!")
        return False

    audio_np = decode_audio(snac_model, codes)

    safe_name = sanitize_filename(text)
    out_path = os.path.join(OUTPUT_DIR, f"ignis_v2_{idx+1:02d}_{category}_{safe_name}.wav")
    duration = save_wav(audio_np, out_path)

    torch.cuda.empty_cache()
    return True, duration


def main():
    print(f"GPU: {torch.cuda.get_device_name(0)}")
    print(f"VRAM: {torch.cuda.get_device_properties(0).total_memory / 1e9:.1f} GB")
    print(f"Generating {len(SAMPLE_LINES)} test samples (v2 model)")

    model, tokenizer, snac_model = load_models()

    os.makedirs(OUTPUT_DIR, exist_ok=True)

    success = 0
    t_total = time.time()
    for i, (category, text) in enumerate(SAMPLE_LINES):
        try:
            result = generate_one(model, tokenizer, snac_model, category, text, i, len(SAMPLE_LINES))
            if result:
                success += 1
        except Exception as e:
            print(f"  ERROR: {e}")
            import traceback
            traceback.print_exc()
            torch.cuda.empty_cache()

    total_time = time.time() - t_total
    print(f"\nDone: {success}/{len(SAMPLE_LINES)} succeeded in {total_time:.1f}s")


if __name__ == "__main__":
    main()
