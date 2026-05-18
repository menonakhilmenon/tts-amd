#!/usr/bin/env python3
"""Validate Orpheus Ignis v3 model for 'ignis' voice name leakage bug."""

import json
import os
import re
import sys
import time
import wave

import requests
import torch
from snac import SNAC

TOKEN_BASE = 128256
START_TOKENS = {TOKEN_BASE + 4, TOKEN_BASE + 5, TOKEN_BASE + 1}
END_TOKENS = {TOKEN_BASE + 2, TOKEN_BASE + 6, TOKEN_BASE + 3, 128009}
TOKEN_RE = re.compile(r"custom_token_(\d+)")
CUSTOM_TOKEN_OFFSET = 128266
CODEBOOK_SIZE = 4096
POS_OFFSETS = [CUSTOM_TOKEN_OFFSET + p * CODEBOOK_SIZE for p in range(7)]

SAMPLE_RATE = 24000
MODEL_NAME = "ignis-orpheus"
OLLAMA_URL = "http://localhost:8000"
OUTPUT_DIR = "/tmp/validate_v3"
MAX_RETRIES = 2

TEST_PHRASES = [
    "Quite.",
    "Move.",
    "Yes.",
    "No.",
    "Come.",
    "Quickly!",
    "Excellent.",
    "Stop.",
    "Wait.",
    "Now.",
    "Shall we proceed?",
    "Is that so?",
    "Are you certain?",
    "What do you think?",
    "How interesting.",
    "The weather is quite pleasant today, wouldn't you agree?",
    "I must admit, I wasn't expecting such a turn of events.",
    "Let us move forward with the plan we discussed earlier.",
    "I see.",
    "I understand.",
    "I shall handle this.",
    "Indeed.",
    "I know.",
    "Ignis.",
    "Ignore that.",
    "The ignition is failing.",
    "The iguana sat on the rock.",
    "A magnificent sight to behold.",
    "Proceed with caution.",
    "Very well then.",
]


def load_snac_model() -> SNAC:
    print("Loading SNAC model...", end=" ", flush=True)
    t0 = time.time()
    model = SNAC.from_pretrained("hubertsiuzdak/snac_24khz").to("cuda")
    print(f"done ({time.time() - t0:.1f}s)")
    return model


def generate_tokens(text: str, timeout: int = 60) -> list[int]:
    prompt = f"ignis: {text}"
    url = f"{OLLAMA_URL}/api/chat"
    payload = {
        "model": MODEL_NAME,
        "messages": [{"role": "user", "content": prompt}],
        "stream": True,
    }

    tokens: list[int] = []
    past_start = False

    with requests.post(url, json=payload, stream=True, timeout=timeout) as resp:
        resp.raise_for_status()
        for line in resp.iter_lines(decode_unicode=True):
            if not line:
                continue
            try:
                chunk = json.loads(line)
            except json.JSONDecodeError:
                continue

            content = ""
            if "message" in chunk and "content" in chunk["message"]:
                content = chunk["message"]["content"]
            elif chunk.get("done"):
                break

            for match in TOKEN_RE.finditer(content):
                token_id = int(match.group(1)) + TOKEN_BASE
                if token_id in START_TOKENS:
                    past_start = True
                    continue
                if not past_start:
                    continue
                if token_id in END_TOKENS:
                    return tokens
                tokens.append(token_id)

    return tokens


def tokens_to_codebooks(tokens: list[int]) -> list[torch.Tensor] | None:
    if len(tokens) % 7 != 0:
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

    return [
        torch.tensor([cb0], dtype=torch.long, device="cuda"),
        torch.tensor([cb1], dtype=torch.long, device="cuda"),
        torch.tensor([cb2], dtype=torch.long, device="cuda"),
    ]


def decode_audio(snac_model: SNAC, tokens: list[int]) -> torch.Tensor | None:
    codes = tokens_to_codebooks(tokens)
    if codes is None:
        return None
    with torch.no_grad():
        return snac_model.decode(codes)


def save_wav(audio: torch.Tensor, path: str):
    audio_np = audio.squeeze().cpu().numpy()
    audio_int16 = (audio_np * 32767).clip(-32768, 32767).astype("<i2")
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(audio_int16.tobytes())


def main():
    import whisper

    if not torch.cuda.is_available():
        print("ERROR: No GPU detected.", file=sys.stderr)
        sys.exit(1)
    print(f"GPU: {torch.cuda.get_device_name(0)}")

    snac_model = load_snac_model()

    print("Loading Whisper 'base' model...", end=" ", flush=True)
    t0 = time.time()
    whisper_model = whisper.load_model("base")
    print(f"done ({time.time() - t0:.1f}s)")

    os.makedirs(OUTPUT_DIR, exist_ok=True)

    results = []

    for idx, phrase in enumerate(TEST_PHRASES):
        print(f"\n[{idx + 1}/{len(TEST_PHRASES)}] \"{phrase}\"")
        wav_path = os.path.join(OUTPUT_DIR, f"{idx + 1:02d}.wav")
        status = "failed"
        transcription = ""

        for attempt in range(1, MAX_RETRIES + 1):
            try:
                tokens = generate_tokens(phrase)
                if not tokens or len(tokens) < 7:
                    if attempt < MAX_RETRIES:
                        print(f"  Attempt {attempt} failed (no tokens), retrying...")
                        time.sleep(1)
                    continue

                audio = decode_audio(snac_model, tokens)
                if audio is None:
                    if attempt < MAX_RETRIES:
                        print(f"  Attempt {attempt} failed (decode error), retrying...")
                        time.sleep(1)
                    continue

                save_wav(audio, wav_path)

                result = whisper_model.transcribe(wav_path, fp16=True)
                transcription = result["text"].strip()

                if "ignis" in transcription.lower():
                    status = "LEAKED"
                else:
                    status = "clean"
                break

            except Exception as e:
                if attempt < MAX_RETRIES:
                    print(f"  Attempt {attempt} failed ({e}), retrying...")
                    time.sleep(1)
                else:
                    print(f"  Attempt {attempt} failed ({e})")

        results.append((phrase, transcription, status))
        label = status.upper()
        print(f"  [{label}] \"{transcription}\"")

    print("\n" + "=" * 80)
    print(f"{'Phrase':<45} {'Transcription':<30} {'Status'}")
    print("-" * 80)
    for phrase, transcription, status in results:
        trunc_phrase = phrase[:43] + ".." if len(phrase) > 45 else phrase
        trunc_trans = transcription[:28] + ".." if len(transcription) > 30 else transcription
        print(f"{trunc_phrase:<45} {trunc_trans:<30} {status}")
    print("-" * 80)

    clean = sum(1 for _, _, s in results if s == "clean")
    leaked = sum(1 for _, _, s in results if s == "LEAKED")
    failed = sum(1 for _, _, s in results if s == "failed")
    total = len(results)

    print(f"\nSummary: {total} tested | {clean} clean | {leaked} leaked | {failed} failed")

    print()
    if leaked == 0:
        print("PASS -- ignis name leakage appears to be FIXED")
    else:
        print(f"FAIL -- {leaked}/{total} clips still have ignis leakage")

    if leaked > 0:
        print("\nLeaked clips:")
        for phrase, transcription, status in results:
            if status == "LEAKED":
                print(f"  \"{phrase}\" -> \"{transcription}\"")


if __name__ == "__main__":
    main()
